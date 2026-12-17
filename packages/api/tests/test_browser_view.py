"""The operator's view of a Run's browser: frames from the runner, the hold and its input back."""

import json
from collections.abc import Callable
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, col, select
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect

from naos_api.auth import require_operator_connection
from naos_api.features import EVERY
from naos_api.models import AuditEvent
from naos_api.users import Principal

Register = Callable[..., dict[str, str]]
CreateRun = Callable[[str], str]
OPERATOR = Principal(user_id="usr_" + "b" * 32, name="beta", features=EVERY, must_change=False)
JPEG = b"\xff\xd8\xff" + b"\x00" * 64


def _bearer(runner: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {runner['token']}"}


def _leased(
    client: TestClient, register: Register, create_run: CreateRun
) -> tuple[dict[str, str], str]:
    runner = register()
    run_id = create_run("browser-alpha")
    client.post(
        f"/api/v1/runners/{runner['runner_id']}/heartbeat",
        json={"capacity": 1},
        headers=_bearer(runner),
    )
    client.get(f"/api/v1/runners/{runner['runner_id']}/runs", headers=_bearer(runner))
    cast(FastAPI, client.app).dependency_overrides[require_operator_connection] = lambda: OPERATOR
    return runner, run_id


def _runner(client: TestClient, runner: dict[str, str], run_id: str) -> WebSocketTestSession:
    return client.websocket_connect(
        f"/api/v1/runners/{runner['runner_id']}/runs/{run_id}/browser", headers=_bearer(runner)
    )


def _state(viewer: WebSocketTestSession) -> dict[str, object]:
    while True:
        text = viewer.receive_text()
        state: dict[str, object] = json.loads(text)
        if "held" in state:
            return state


def _events(session: Session, event: str) -> list[AuditEvent]:
    session.expire_all()
    return list(session.exec(select(AuditEvent).where(col(AuditEvent.event) == event)).all())


def test_a_viewer_sees_frames_takes_the_browser_and_hands_it_back(
    client: TestClient, register: Register, create_run: CreateRun, session: Session
) -> None:
    runner, run_id = _leased(client, register, create_run)

    with _runner(client, runner, run_id) as shipped:
        shipped.send_text(json.dumps({"viewport": {"width": 1280, "height": 800}}))
        shipped.send_bytes(JPEG)
        with client.websocket_connect(f"/api/v1/runs/{run_id}/browser") as viewer:
            got = [viewer.receive() for _ in range(3)]
            texts = [json.loads(message["text"]) for message in got if "text" in message]
            assert {"attached": True, "held": False, "user": None, "mine": False} in texts
            assert {"viewport": {"width": 1280, "height": 800}} in texts
            assert [message["bytes"] for message in got if "bytes" in message] == [JPEG]

            viewer.send_text(json.dumps({"input": {"type": "text", "text": "ignored"}}))
            viewer.send_text(json.dumps({"take": True}))
            assert json.loads(shipped.receive_text()) == {"held": True, "user": "beta"}
            assert _state(viewer)["mine"] is True
            viewer.send_text(json.dumps({"input": {"type": "text", "text": "hunter2"}}))
            assert json.loads(shipped.receive_text()) == {
                "input": {"type": "text", "text": "hunter2"}
            }
            viewer.send_text(json.dumps({"release": True}))
            assert json.loads(shipped.receive_text()) == {"held": False}
            assert _state(viewer)["held"] is False

    taken = _events(session, "browser_taken")
    back = _events(session, "browser_handed_back")
    assert [(event.actor, event.run_id) for event in taken] == [("operator", run_id)]
    assert [event.data["reason"] for event in back] == ["handed back"]
    rows = session.exec(select(AuditEvent)).all()
    assert all("hunter2" not in json.dumps(row.data) for row in rows)


def test_a_holder_that_leaves_hands_the_browser_back(
    client: TestClient, register: Register, create_run: CreateRun, session: Session
) -> None:
    runner, run_id = _leased(client, register, create_run)

    view = f"/api/v1/runs/{run_id}/browser"
    with _runner(client, runner, run_id) as shipped, client.websocket_connect(view) as viewer:
        _state(viewer)
        viewer.send_text(json.dumps({"take": True}))
        assert json.loads(shipped.receive_text())["held"] is True
        viewer.close()
        assert json.loads(shipped.receive_text()) == {"held": False}

    assert [event.data["reason"] for event in _events(session, "browser_handed_back")] == [
        "the viewer left"
    ]


def test_a_second_viewer_cannot_take_a_held_browser_or_type_into_it(
    client: TestClient, register: Register, create_run: CreateRun
) -> None:
    runner, run_id = _leased(client, register, create_run)

    view = f"/api/v1/runs/{run_id}/browser"
    with _runner(client, runner, run_id) as shipped, client.websocket_connect(view) as first:
        _state(first)
        first.send_text(json.dumps({"take": True}))
        assert json.loads(shipped.receive_text())["held"] is True
        with client.websocket_connect(view) as second:
            assert _state(second) == {"attached": True, "held": True, "user": "beta", "mine": False}
            second.send_text(json.dumps({"take": True}))
            assert _state(second)["mine"] is False
            second.send_text(json.dumps({"input": {"type": "text", "text": "gamma"}}))
            second.send_text(json.dumps({"release": True}))
            first.send_text(json.dumps({"input": {"type": "text", "text": "alpha"}}))
            assert json.loads(shipped.receive_text()) == {
                "input": {"type": "text", "text": "alpha"}
            }


def test_a_runner_that_comes_back_is_told_the_hold(
    client: TestClient, register: Register, create_run: CreateRun
) -> None:
    runner, run_id = _leased(client, register, create_run)

    with client.websocket_connect(f"/api/v1/runs/{run_id}/browser") as viewer:
        assert _state(viewer)["attached"] is False
        viewer.send_text(json.dumps({"take": True}))
        assert _state(viewer)["mine"] is True
        with _runner(client, runner, run_id) as shipped:
            assert json.loads(shipped.receive_text()) == {"held": True, "user": "beta"}


def test_a_browser_view_of_an_unknown_run_is_refused(client: TestClient) -> None:
    cast(FastAPI, client.app).dependency_overrides[require_operator_connection] = lambda: OPERATOR

    with (
        pytest.raises(WebSocketDisconnect) as refused,
        client.websocket_connect("/api/v1/runs/run_missing/browser"),
    ):
        raise AssertionError("the view opened")

    assert (refused.value.code, refused.value.reason) == (1008, "run_not_found")


def test_a_frame_too_large_ends_the_runner_socket(
    client: TestClient, register: Register, create_run: CreateRun
) -> None:
    runner, run_id = _leased(client, register, create_run)

    with _runner(client, runner, run_id) as shipped:
        shipped.send_bytes(b"\x00" * (1024 * 1024 + 1))
        message = shipped.receive()
        assert message["type"] == "websocket.close" and message["code"] == 1009
