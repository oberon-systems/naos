import asyncio
import json
import logging
import re
from collections.abc import Callable, Mapping
from functools import partial
from typing import Annotated, Any

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect, WebSocketException, status
from sqlmodel import Session

from naos_api import checkpoints, merges, runners
from naos_api.auth import require_operator_connection, require_runner_connection
from naos_api.clock import clock_of
from naos_api.content_hub import Absent, ContentHub, Piece
from naos_api.db import Database
from naos_api.errors import ContentUnavailableError, DomainError
from naos_api.runners import RunnerPrincipal

SIDES = {"host": 0, "agent": 1}
MAX_LENGTH = 256 * 1024
MAX_OFFSET = 2**63 - 1
ANSWER_SECONDS = 10.0
# The runner's answer starts with the ask it answers and the side's whole size.
ID_BYTES = 8
SIZE_BYTES = 8
RUNNER_ERRORS = {
    "read_failed": "the runner could not read this range",
    "tools_failed": "the server did not list its tools",
    "card_failed": "the runner could not fetch the agent's card",
}

log = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_operator_connection)])
runner_router = APIRouter()


async def _in_session[T](db: Database, call: Callable[[Session], T]) -> T:
    def run() -> T:
        with Session(db.engine) as session:
            return call(session)

    return await asyncio.to_thread(run)


def _range(text: str | None) -> tuple[str, int, int] | None:
    try:
        wanted = json.loads(text or "")
        side, offset, length = wanted["side"], wanted["offset"], wanted["length"]
    except (TypeError, ValueError, KeyError):
        return None
    # A bool is an int to Python, and the runner reads the offset as a u64 it then drops.
    numbers = (offset, length)
    if side not in SIDES or not all(type(number) is int for number in numbers):
        return None
    if not 0 <= offset <= MAX_OFFSET or not 0 < length <= MAX_LENGTH:
        return None
    return side, offset, length


# One entry's content, read in ranges: a text frame asks for one, a binary frame
# answers it as side, offset and the side's size, then the bytes as the runner read them.
@router.websocket("/runs/{run_id}/merge/entries/{index}/content")
async def content(websocket: WebSocket, run_id: str, index: int) -> None:
    viewed = partial(merges.viewed, run_id=run_id, index=index)
    await _serve(websocket, viewed, {"run_id": run_id, "index": index})


# The same for an entry of a checkpoint: the runner reads it from that checkpoint's copy.
@router.websocket("/runs/{run_id}/checkpoints/{seq}/entries/{index}/content")
async def checkpoint_content(websocket: WebSocket, run_id: str, seq: int, index: int) -> None:
    viewed = partial(checkpoints.viewed, run_id=run_id, seq=seq, index=index)
    await _serve(websocket, viewed, {"run_id": run_id, "checkpoint": seq, "index": index})


async def _serve(
    websocket: WebSocket, viewed: Callable[[Session], str], names: Mapping[str, Any]
) -> None:
    db: Database = websocket.app.state.db
    hub: ContentHub = websocket.app.state.content_hub
    try:
        runner_id = await _in_session(db, viewed)
    except DomainError as err:
        raise WebSocketException(status.WS_1008_POLICY_VIOLATION, err.code) from err
    await websocket.accept()
    try:
        while (message := await websocket.receive())["type"] != "websocket.disconnect":
            asked = _range(message.get("text"))
            if asked is None:
                continue
            side, offset, length = asked
            ask = {**names, "side": side, "offset": offset}
            try:
                await _in_session(
                    db, partial(runners.serving, runner_id=runner_id, now=clock_of(websocket.app)())
                )
                answer = await hub.ask(runner_id, {**ask, "length": length}, ANSWER_SECONDS)
            except DomainError as err:
                log.info("content refused %s: %s", err.code, err)
                failed = {"side": side, "offset": offset, "error": err.code}
                await websocket.send_text(json.dumps(failed))
                continue
            if isinstance(answer, Absent):
                absent = {"side": side, "offset": offset, "absent": True}
                await websocket.send_text(json.dumps(absent))
                continue
            head = bytes([SIDES[side]]) + offset.to_bytes(8, "big")
            await websocket.send_bytes(head + answer.size.to_bytes(8, "big") + answer.data)
    except WebSocketDisconnect:
        return


def _answered(hub: ContentHub, runner_id: str, message: Mapping[str, Any]) -> None:
    frame = message.get("bytes")
    if isinstance(frame, bytes) and len(frame) >= ID_BYTES + SIZE_BYTES:
        ask_id = int.from_bytes(frame[:ID_BYTES], "big")
        size = int.from_bytes(frame[ID_BYTES : ID_BYTES + SIZE_BYTES], "big")
        hub.answer(runner_id, ask_id, Piece(size=size, data=frame[ID_BYTES + SIZE_BYTES :]))
        return
    try:
        reply = json.loads(str(message.get("text") or ""))
        ask_id = int(reply["id"])
    except (TypeError, ValueError, KeyError):
        return
    if reply.get("absent") is True:
        hub.answer(runner_id, ask_id, Absent())
    else:
        hub.answer(runner_id, ask_id, _failed(reply))


# The runner's own error text stays in its log; the viewer gets a fixed text and the id to find it.
def _failed(reply: Mapping[str, Any]) -> ContentUnavailableError:
    error_id = str(reply.get("error_id", ""))
    if not re.fullmatch(r"[0-9a-f]{1,32}", error_id):
        error_id = "none"
    error = str(reply.get("error"))
    text = RUNNER_ERRORS.get(error, "the runner could not answer")
    code = f"runner_{error}" if error in RUNNER_ERRORS else "runner_failed"
    return ContentUnavailableError(f"{text} (error {error_id})", code=code)


async def _to_runner(websocket: WebSocket, outbox: "asyncio.Queue[str]") -> None:
    while True:
        await websocket.send_text(await outbox.get())


# The runner dials this once and keeps it: the asks of every operator viewing a
# Run it holds changes for travel down it.
@runner_router.websocket("/runners/{runner_id}/content")
async def runner_content(
    websocket: WebSocket,
    principal: Annotated[RunnerPrincipal, Depends(require_runner_connection)],
) -> None:
    db: Database = websocket.app.state.db
    hub: ContentHub = websocket.app.state.content_hub
    runner_id = principal.runner_id
    try:
        await _in_session(
            db, partial(runners.serving, runner_id=runner_id, now=clock_of(websocket.app)())
        )
    except DomainError as err:
        raise WebSocketException(status.WS_1008_POLICY_VIOLATION, err.code) from err
    # registered before the accept, so an ask that follows it at once finds the socket
    with hub.runner(runner_id) as outbox:
        await websocket.accept()
        sender = asyncio.create_task(_to_runner(websocket, outbox))
        try:
            while (message := await websocket.receive())["type"] != "websocket.disconnect":
                _answered(hub, runner_id, message)
        except WebSocketDisconnect:
            return
        finally:
            sender.cancel()
