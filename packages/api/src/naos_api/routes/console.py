import asyncio
import json
import re
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect, WebSocketException, status
from fastapi.security.utils import get_authorization_scheme_param
from sqlmodel import Session

from naos_api import consoles, credentials, direct_consoles, runners, users
from naos_api.audit import Who
from naos_api.auth import (
    RequiresConnection,
    require_operator_connection,
    require_runner_connection,
)
from naos_api.clock import clock_of
from naos_api.console_hub import ConsoleHub, Outbox, OutboxFull
from naos_api.db import Database
from naos_api.errors import DomainError, LeaseError, NotFoundError
from naos_api.features import Feature
from naos_api.models import ConsoleSize
from naos_api.routes.deps import ConsoleLimitDep
from naos_api.runners import RunnerPrincipal

POLL_SECONDS = 0.5
FRAME_BYTES = 32 * 1024
# Every frame the runner sends begins with the offset its bytes start at.
OFFSET_BYTES = 8
MAX_FRAME = OFFSET_BYTES + 64 * 1024
# A paste arrives as one frame; the server takes far larger websocket messages than this.
MAX_KEYS = 64 * 1024
MAX_SIZE_TEXT = 1024
STORE_FRAMES = 64
RECHECK_SECONDS = 5.0
# How long a viewer waits for the store to catch up with a frame ahead of it.
GAP_TRIES = 10
GAP_WAIT = 0.05
# A runner names each direct attach itself; four are plenty for one guest console.
DIRECT_ID = re.compile(r"dc_[0-9a-f]{32}")
MAX_DIRECT = 4

router = APIRouter(dependencies=[Depends(require_operator_connection)])
# The runner carries its own credentials, so its socket has its own router.
runner_router = APIRouter()


async def _in_session[T](db: Database, call: Callable[[Session], T]) -> T:
    def run() -> T:
        with Session(db.engine) as session:
            return call(session)

    return await asyncio.to_thread(run)


async def _send(websocket: WebSocket, data: bytes) -> None:
    for start in range(0, len(data), FRAME_BYTES):
        await websocket.send_bytes(data[start : start + FRAME_BYTES])


def _size_frame(size: ConsoleSize, redraw: bool = False) -> str:
    frame: dict[str, int | bool | str] = {"cols": size.cols, "rows": size.rows, "owner": size.owner}
    if redraw:
        frame["redraw"] = True
    return json.dumps(frame)


# The keys of whoever drives, handed to the runner in memory. They are never
# stored and never audited: an operator types secrets, and the log already holds
# whatever the guest echoed back.
async def _typed(
    db: Database, hub: ConsoleHub, run_id: str, owner: str, keys: bytes, driving: bool
) -> bool:
    size = await _in_session(db, partial(consoles.size, run_id=run_id))
    if size is None or size.owner != owner or not hub.attached(run_id):
        return driving
    # the taking is recorded before the first key travels, so a socket that closes
    # straight after still leaves the audit entry behind
    if not driving:
        await _in_session(db, partial(consoles.took_keyboard, run_id=run_id, view=size.view))
    hub.to_runner(run_id, keys)
    return True


async def _until_disconnect(
    websocket: WebSocket, db: Database, hub: ConsoleHub, run_id: str, owner: str
) -> None:
    driving = False
    while (message := await websocket.receive())["type"] != "websocket.disconnect":
        if (keys := message.get("bytes")) is not None:
            if len(keys) > MAX_KEYS:
                await websocket.close(status.WS_1009_MESSAGE_TOO_BIG, "keys frame too large")
                return
            try:
                driving = await _typed(db, hub, run_id, owner, keys, driving)
            except OutboxFull:
                await websocket.close(status.WS_1013_TRY_AGAIN_LATER, "the runner is not reading")
                return
            continue
        text = message.get("text") or ""
        if len(text) > MAX_SIZE_TEXT:
            continue
        # a viewer says how big its grid is, and takes the claim when its operator acts
        try:
            wanted = json.loads(text)
            cols, rows = int(wanted["cols"]), int(wanted["rows"])
            view = str(wanted["view"])
            take = wanted.get("take") is True
        except (TypeError, ValueError, KeyError, AttributeError):
            continue
        try:
            size = await _in_session(
                db,
                partial(
                    consoles.resize,
                    run_id=run_id,
                    cols=cols,
                    rows=rows,
                    owner=owner,
                    view=view,
                    now=int(time.time()),
                    take=take,
                ),
            )
        except DomainError:
            continue
        # only the guest's own grid travels; a viewer that lost the claim resizes nothing
        if size.owner == owner:
            try:
                hub.to_runner(run_id, _size_frame(size, redraw=take))
            except OutboxFull:
                await websocket.close(status.WS_1013_TRY_AGAIN_LATER, "the runner is not reading")
                return
        await websocket.send_text(
            json.dumps({"driving": size.owner == owner, "cols": size.cols, "rows": size.rows})
        )


@router.websocket(
    "/runs/{run_id}/attach", dependencies=[Depends(RequiresConnection(Feature.RUNS_OPERATE))]
)
async def attach(websocket: WebSocket, run_id: str, replay: Literal["all", "none"] = "all") -> None:
    db: Database = websocket.app.state.db
    hub: ConsoleHub = websocket.app.state.console_hub
    try:
        await _in_session(db, partial(consoles.attached, run_id=run_id))
    except NotFoundError as err:
        raise WebSocketException(status.WS_1008_POLICY_VIOLATION, err.code) from err
    await websocket.accept()
    owner = uuid4().hex
    listener = asyncio.create_task(_until_disconnect(websocket, db, hub, run_id, owner))
    # The handshake verified it; a test that overrides that check sends none.
    credential = websocket.headers.get("x-credential")
    watcher = asyncio.create_task(
        _watch(db, partial(_still_signed_in, credential=credential), clock_of(websocket.app))
        if credential is not None
        else asyncio.Event().wait()
    )
    offset = 0
    try:
        # registered before the history is read, so nothing that arrives meanwhile is lost
        with hub.viewer(run_id) as live:
            # A terminal client starts at the live end; the guest redraws once it takes the size.
            if replay == "none":
                offset = await _in_session(db, partial(consoles.held, run_id=run_id))
            while not listener.done() and not watcher.done():
                tail = await _in_session(db, partial(consoles.tail, run_id=run_id, after=offset))
                if tail.end > offset:
                    await _send(websocket, tail.data)
                    offset = tail.end
                    continue
                if tail.done:
                    await websocket.close()
                    return
                break
            # From here the terminal gets the raw bytes as the runner read them; the
            # store only covers what reached another worker, or the run's end.
            while not listener.done() and not watcher.done():
                try:
                    got = await asyncio.wait_for(live.get(), timeout=POLL_SECONDS)
                except TimeoutError:
                    got = None
                if got is None:
                    tail = await _in_session(
                        db, partial(consoles.tail, run_id=run_id, after=offset)
                    )
                    if tail.end > offset:
                        await _send(websocket, tail.data)
                        offset = tail.end
                    elif tail.done:
                        await websocket.close()
                        return
                    continue
                start, data = got
                # the frames before this one may still be on their way into the store
                for _ in range(GAP_TRIES):
                    if start <= offset:
                        break
                    tail = await _in_session(
                        db, partial(consoles.tail, run_id=run_id, after=offset)
                    )
                    if tail.end > offset:
                        await _send(websocket, tail.data)
                        offset = tail.end
                    else:
                        await asyncio.sleep(GAP_WAIT)
                if start + len(data) > offset:
                    await _send(websocket, data[max(offset - start, 0) :])
                    offset = start + len(data)
        if watcher.done():
            await websocket.close(status.WS_1008_POLICY_VIOLATION, "the credential has ended")
    except WebSocketDisconnect:
        return
    finally:
        listener.cancel()
        watcher.cancel()
        # the next viewer takes the size over at once, not after the claim ages
        await _in_session(db, partial(consoles.release, run_id=run_id, owner=owner))


# The store is written in order and apart from the socket, so a commit never
# stands between a key and its echo.
async def _keep(
    db: Database,
    runner_id: str,
    run_id: str,
    limit: int,
    store: "asyncio.Queue[tuple[int, bytes] | None]",
    clock: Callable[[], int],
) -> None:
    while (item := await store.get()) is not None:
        offset, data = item
        await _in_session(
            db,
            partial(
                consoles.append,
                runner_id=runner_id,
                run_id=run_id,
                offset=offset,
                data=data,
                limit=limit,
                now=clock(),
            ),
        )


def _still_held(session: Session, runner_id: str, run_id: str, token: str, now: int) -> None:
    principal = runners.authenticate(session, token, now)
    if principal is None or principal.runner_id != runner_id:
        raise LeaseError(
            f"runner {runner_id} no longer holds credentials", code="runner_credentials_dropped"
        )
    consoles.hold(session, runner_id, run_id, now)


def _still_signed_in(session: Session, credential: str, now: int) -> None:
    user_id = credentials.user_of(credential)
    if (
        user_id is None
        or not credentials.current(session, credential, now)
        or users.principal_of(session, user_id) is None
    ):
        raise DomainError("the operator's credential has ended", code="credential_ended")


# The lease and the token are checked again while the socket stays open, so a lapse or a
# revocation ends it even when the runner has gone quiet.
async def _watch(db: Database, still: Callable[..., None], clock: Callable[[], int]) -> None:
    while True:
        await asyncio.sleep(RECHECK_SECONDS)
        await _in_session(db, partial(still, now=clock()))


@dataclass
class _Direct:
    who: Who
    credential: str
    typing: bool = False


def _tell(outbox: Outbox, frame: dict[str, object]) -> None:
    text = json.dumps(frame)
    if not outbox.offer(text):
        raise OutboxFull("the runner is not reading")
    outbox.put(text)


# What a direct attach sends through the runner: its ticket, its size and claim, that its
# operator types, or that it ended. The API keeps the claim and the audit for it.
async def _direct(
    db: Database,
    outbox: Outbox,
    run_id: str,
    runner_id: str,
    directs: dict[str, _Direct],
    text: str,
    clock: Callable[[], int],
) -> None:
    try:
        asked = json.loads(text)
        sid = str(asked["direct"])
    except (TypeError, ValueError, KeyError, AttributeError):
        return
    if not DIRECT_ID.fullmatch(sid):
        return
    if "ticket" in asked:
        redeemed = None
        if sid not in directs and len(directs) < MAX_DIRECT:
            redeemed = await _in_session(
                db,
                partial(
                    direct_consoles.redeem,
                    runner_id=runner_id,
                    run_id=run_id,
                    ticket=str(asked["ticket"]),
                    now=clock(),
                ),
            )
        if redeemed is None:
            _tell(outbox, {"direct": sid, "refused": "the ticket was refused"})
            return
        directs[sid] = _Direct(redeemed.who, redeemed.credential)
        _tell(outbox, {"direct": sid, "attached": True, "user": redeemed.who.name})
        return
    held = directs.get(sid)
    if held is None:
        return
    if asked.get("end") is True:
        directs.pop(sid, None)
        await _in_session(db, partial(consoles.release, run_id=run_id, owner=sid))
        return
    if asked.get("typing") is True:
        if not held.typing:
            await _in_session(db, partial(direct_consoles.typing, run_id=run_id, who=held.who))
            held.typing = True
        _tell(outbox, {"direct": sid, "typing": True})
        return
    try:
        cols, rows = int(asked["cols"]), int(asked["rows"])
        take = asked.get("take") is True
        size = await _in_session(
            db,
            partial(
                consoles.resize,
                run_id=run_id,
                cols=cols,
                rows=rows,
                owner=sid,
                view="terminal",
                now=clock(),
                take=take,
            ),
        )
    except (TypeError, ValueError, KeyError, DomainError):
        return
    if size.owner == sid:
        outbox_frame = _size_frame(size, redraw=take)
        if not outbox.offer(outbox_frame):
            raise OutboxFull("the runner is not reading")
        outbox.put(outbox_frame)
    _tell(
        outbox,
        {"direct": sid, "driving": size.owner == sid, "cols": size.cols, "rows": size.rows},
    )


# A direct attach lasts while its operator's login does, the runner lets it, and
# the operator may still operate runs.
async def _recheck_directs(
    db: Database,
    outbox: Outbox,
    run_id: str,
    runner_id: str,
    directs: dict[str, _Direct],
    clock: Callable[[], int],
) -> None:
    while True:
        await asyncio.sleep(RECHECK_SECONDS)
        for sid, held in list(directs.items()):
            still = await _in_session(
                db,
                partial(
                    direct_consoles.holds,
                    runner_id=runner_id,
                    user_id=held.who.user_id,
                    credential=held.credential,
                    now=clock(),
                ),
            )
            if still or directs.get(sid) is not held:
                continue
            directs.pop(sid, None)
            await _in_session(db, partial(consoles.release, run_id=run_id, owner=sid))
            _tell(outbox, {"direct": sid, "end": "the direct attach is no longer allowed"})


async def _to_runner(websocket: WebSocket, outbox: Outbox) -> None:
    while True:
        frame = await outbox.get()
        if isinstance(frame, str):
            await websocket.send_text(frame)
        else:
            await websocket.send_bytes(frame)


# The live console: output arrives as the runner reads it and the keys of whoever
# drives go back the same way. The console report stays the fallback for a runner
# whose socket is down, and both carry offsets, so neither loses a byte.
@runner_router.websocket("/runners/{runner_id}/runs/{run_id}/console")
async def runner_console(
    websocket: WebSocket,
    run_id: str,
    principal: Annotated[RunnerPrincipal, Depends(require_runner_connection)],
    limit: ConsoleLimitDep,
) -> None:
    db: Database = websocket.app.state.db
    hub: ConsoleHub = websocket.app.state.console_hub
    clock = clock_of(websocket.app)
    token = get_authorization_scheme_param(websocket.headers.get("authorization"))[1]
    still = partial(_still_held, runner_id=principal.runner_id, run_id=run_id, token=token)
    # checked before a byte is let through: from here on the output reaches the
    # terminals ahead of the store, and so ahead of its own lease check
    try:
        await _in_session(db, partial(still, now=clock()))
    except DomainError as err:
        raise WebSocketException(status.WS_1008_POLICY_VIOLATION, err.code) from err
    await websocket.accept()
    store: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(STORE_FRAMES)
    directs: dict[str, _Direct] = {}
    with hub.runner(run_id) as outbox:
        sender = asyncio.create_task(_to_runner(websocket, outbox))
        keeper = asyncio.create_task(_keep(db, principal.runner_id, run_id, limit, store, clock))
        watcher = asyncio.create_task(_watch(db, still, clock))
        rechecker = asyncio.create_task(
            _recheck_directs(db, outbox, run_id, principal.runner_id, directs, clock)
        )
        try:
            if (size := await _in_session(db, partial(consoles.size, run_id=run_id))) is not None:
                await websocket.send_text(_size_frame(size))
            while True:
                # a store that refuses ends the socket at once, not on the next frame
                receiving = asyncio.create_task(websocket.receive())
                await asyncio.wait(
                    {receiving, keeper, sender, watcher, rechecker},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not receiving.done():
                    receiving.cancel()
                    break
                message = receiving.result()
                if message["type"] == "websocket.disconnect":
                    return
                if (text := message.get("text")) is not None:
                    if len(text) <= MAX_SIZE_TEXT:
                        try:
                            await _direct(
                                db, outbox, run_id, principal.runner_id, directs, text, clock
                            )
                        except OutboxFull:
                            await websocket.close(
                                status.WS_1013_TRY_AGAIN_LATER, "the runner is not reading"
                            )
                            return
                    continue
                frame = message.get("bytes")
                # an offset with no bytes after it is no output, and would only feed the queues
                if frame is None or len(frame) <= OFFSET_BYTES:
                    continue
                if len(frame) > MAX_FRAME:
                    await websocket.close(status.WS_1009_MESSAGE_TOO_BIG, "frame too large")
                    return
                offset, data = int.from_bytes(frame[:OFFSET_BYTES], "big"), frame[OFFSET_BYTES:]
                if offset >= limit:
                    await websocket.close(status.WS_1008_POLICY_VIOLATION, "console log full")
                    return
                data = data[: limit - offset]
                # an echo reaches the terminal and the runner moves on before any commit;
                # viewers cut what they already have by offset
                hub.publish(run_id, offset, data)
                await store.put((offset, data))
                await websocket.send_text(json.dumps({"offset": offset + len(data)}))
            for task in (keeper, watcher):
                if task.done() and isinstance(refused := task.exception(), DomainError):
                    await websocket.close(status.WS_1008_POLICY_VIOLATION, refused.code)
                    break
        except WebSocketDisconnect:
            return
        finally:
            sender.cancel()
            watcher.cancel()
            rechecker.cancel()
            for sid in list(directs):
                await _in_session(db, partial(consoles.release, run_id=run_id, owner=sid))
            # what already arrived still reaches the store
            if not keeper.done():
                await store.put(None)
            with suppress(Exception):
                await keeper
