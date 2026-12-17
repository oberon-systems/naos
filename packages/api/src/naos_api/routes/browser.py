import asyncio
import json
from contextlib import suppress
from functools import partial
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect, WebSocketException, status
from fastapi.security.utils import get_authorization_scheme_param
from sqlmodel import Session

from naos_api import audit
from naos_api.auth import RequiresConnection, require_operator_connection, require_runner_connection
from naos_api.browser_hub import BrowserHub, Holder
from naos_api.clock import clock_of
from naos_api.console_hub import Outbox, OutboxFull
from naos_api.db import Database
from naos_api.errors import DomainError, NotFoundError
from naos_api.features import Feature
from naos_api.routes.console import _in_session, _still_held, _still_signed_in, _watch
from naos_api.runners import RunnerPrincipal
from naos_api.runs import get_run
from naos_api.users import Principal

MAX_FRAME = 1024 * 1024
MAX_TEXT = 1024
MAX_INPUT = 8 * 1024
MAX_SIDE = 10_000

router = APIRouter(dependencies=[Depends(require_operator_connection)])
runner_router = APIRouter()


def _record(session: Session, event: str, run_id: str, **fields: Any) -> None:
    get_run(session, run_id)
    audit.record(session, event, actor="operator", run_id=run_id, **fields)
    session.commit()


async def _to_runner(websocket: WebSocket, outbox: Outbox) -> None:
    while True:
        await websocket.send_text(str(await outbox.get()))


def _viewport(text: str) -> str | None:
    if len(text) > MAX_TEXT:
        return None
    try:
        size = json.loads(text)["viewport"]
        width, height = int(size["width"]), int(size["height"])
    except (TypeError, ValueError, KeyError):
        return None
    if not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE):
        return None
    return json.dumps({"viewport": {"width": width, "height": height}})


# The runner sends the browser's frames and its size, and gets back who holds it and the
# input of the holder. A runner that comes back is told the hold at once.
@runner_router.websocket("/runners/{runner_id}/runs/{run_id}/browser")
async def runner_browser(
    websocket: WebSocket,
    run_id: str,
    principal: Annotated[RunnerPrincipal, Depends(require_runner_connection)],
) -> None:
    db: Database = websocket.app.state.db
    hub: BrowserHub = websocket.app.state.browser_hub
    clock = clock_of(websocket.app)
    token = get_authorization_scheme_param(websocket.headers.get("authorization"))[1]
    still = partial(_still_held, runner_id=principal.runner_id, run_id=run_id, token=token)
    try:
        await _in_session(db, partial(still, now=clock()))
    except DomainError as err:
        raise WebSocketException(status.WS_1008_POLICY_VIOLATION, err.code) from err
    await websocket.accept()
    with hub.runner(run_id) as outbox:
        hub.broadcast(run_id)
        if (held := hub.holder(run_id)) is not None:
            await websocket.send_text(json.dumps({"held": True, "user": held.who.name}))
        sender = asyncio.create_task(_to_runner(websocket, outbox))
        watcher = asyncio.create_task(_watch(db, still, clock))
        try:
            while True:
                receiving = asyncio.create_task(websocket.receive())
                await asyncio.wait(
                    {receiving, sender, watcher}, return_when=asyncio.FIRST_COMPLETED
                )
                if not receiving.done():
                    receiving.cancel()
                    if watcher.done() and isinstance(watcher.exception(), DomainError):
                        await websocket.close(status.WS_1008_POLICY_VIOLATION, "run_not_held")
                    return
                message = receiving.result()
                if message["type"] == "websocket.disconnect":
                    return
                if (frame := message.get("bytes")) is not None:
                    if len(frame) > MAX_FRAME:
                        await websocket.close(status.WS_1009_MESSAGE_TOO_BIG, "frame too large")
                        return
                    hub.publish_frame(run_id, frame)
                elif (viewport := _viewport(message.get("text") or "")) is not None:
                    hub.publish_viewport(run_id, viewport)
        except WebSocketDisconnect:
            return
        finally:
            sender.cancel()
            watcher.cancel()


async def _hand_back(db: Database, hub: BrowserHub, run_id: str, owner: str, reason: str) -> None:
    if not hub.hand_back(run_id, owner):
        return
    try:
        await _in_session(
            db, partial(_record, event="browser_handed_back", run_id=run_id, reason=reason)
        )
    finally:
        with suppress(OutboxFull):
            hub.to_runner(run_id, json.dumps({"held": False}))
        hub.broadcast(run_id)


async def _listen(
    websocket: WebSocket, db: Database, hub: BrowserHub, run_id: str, holder: Holder
) -> None:
    owner = holder.owner
    while (message := await websocket.receive())["type"] != "websocket.disconnect":
        text = message.get("text")
        if text is None or len(text) > MAX_INPUT:
            continue
        try:
            asked = json.loads(text)
        except ValueError:
            continue
        if not isinstance(asked, dict):
            continue
        if asked.get("take") is True:
            if hub.take(run_id, holder):
                # recorded before the runner hears of it, so the hold never goes unaudited
                await _in_session(db, partial(_record, event="browser_taken", run_id=run_id))
                hub.to_runner(run_id, json.dumps({"held": True, "user": holder.who.name}))
            hub.broadcast(run_id)
        elif asked.get("release") is True:
            await _hand_back(db, hub, run_id, owner, "handed back")
        elif isinstance(asked.get("input"), dict):
            held = hub.holder(run_id)
            # the holder's input goes to the runner in memory and is never stored or logged
            if held is not None and held.owner == owner:
                hub.to_runner(run_id, json.dumps({"input": asked["input"]}))


async def _pump(websocket: WebSocket, viewer: Any) -> None:
    while True:
        item = await viewer.get()
        if isinstance(item, bytes):
            await websocket.send_bytes(item)
        else:
            await websocket.send_text(item)


# An operator watches the browser of a Run and may take it over: while they hold it, the
# agent's browser calls are refused, and what they type goes only to the browser.
@router.websocket("/runs/{run_id}/browser")
async def browser(
    websocket: WebSocket,
    run_id: str,
    principal: Annotated[Principal, Depends(RequiresConnection(Feature.RUNS_OPERATE))],
) -> None:
    db: Database = websocket.app.state.db
    hub: BrowserHub = websocket.app.state.browser_hub
    try:
        await _in_session(db, partial(get_run, run_id=run_id))
    except NotFoundError as err:
        raise WebSocketException(status.WS_1008_POLICY_VIOLATION, err.code) from err
    await websocket.accept()
    holder = Holder(owner=uuid4().hex, who=principal.who)
    credential = websocket.headers.get("x-credential")
    watcher = asyncio.create_task(
        _watch(db, partial(_still_signed_in, credential=credential), clock_of(websocket.app))
        if credential is not None
        else asyncio.Event().wait()
    )
    try:
        with hub.viewer(run_id, holder.owner) as viewer:
            viewer.text(hub.state(run_id, holder.owner))
            listener = asyncio.create_task(_listen(websocket, db, hub, run_id, holder))
            pump = asyncio.create_task(_pump(websocket, viewer))
            try:
                await asyncio.wait({listener, pump, watcher}, return_when=asyncio.FIRST_COMPLETED)
                if listener.done() and isinstance(listener.exception(), OutboxFull):
                    await websocket.close(
                        status.WS_1013_TRY_AGAIN_LATER, "the runner is not reading"
                    )
                elif watcher.done():
                    await websocket.close(
                        status.WS_1008_POLICY_VIOLATION, "the credential has ended"
                    )
            finally:
                listener.cancel()
                pump.cancel()
    except WebSocketDisconnect:
        return
    finally:
        watcher.cancel()
        await _hand_back(db, hub, run_id, holder.owner, "the viewer left")
