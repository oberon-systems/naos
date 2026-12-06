import asyncio
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect, WebSocketException, status
from sqlmodel import Session

from naos_api import runners
from naos_api.auth import require_runner_connection
from naos_api.clock import clock_of
from naos_api.errors import DomainError
from naos_api.runners import RunnerPrincipal
from naos_api.wake import WakeHub

runner_router = APIRouter()


def _serving(websocket: WebSocket, runner_id: str) -> None:
    with Session(websocket.app.state.db.engine) as session:
        runners.serving(session, runner_id=runner_id, now=clock_of(websocket.app)())


async def _until_closed(websocket: WebSocket) -> None:
    while (await websocket.receive())["type"] != "websocket.disconnect":
        pass


# The runner dials this once and keeps it; each "wake" asks it for a pass at once.
@runner_router.websocket("/runners/{runner_id}/wake")
async def runner_wake(
    websocket: WebSocket,
    principal: Annotated[RunnerPrincipal, Depends(require_runner_connection)],
) -> None:
    hub: WakeHub = websocket.app.state.wake_hub
    try:
        await asyncio.to_thread(partial(_serving, websocket, principal.runner_id))
    except DomainError as err:
        raise WebSocketException(status.WS_1008_POLICY_VIOLATION, str(err)[:120]) from err
    with hub.runner(principal.runner_id) as woken:
        await websocket.accept()
        closed = asyncio.create_task(_until_closed(websocket))
        try:
            while True:
                wait = asyncio.create_task(woken.wait())
                await asyncio.wait({closed, wait}, return_when=asyncio.FIRST_COMPLETED)
                if closed.done():
                    wait.cancel()
                    return
                woken.clear()
                await websocket.send_text("wake")
        except WebSocketDisconnect:
            return
        finally:
            closed.cancel()
