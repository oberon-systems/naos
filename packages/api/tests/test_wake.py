from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from naos_api.wake import wake_runners

Register = Callable[..., dict[str, str]]


def _bearer(runner: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {runner['token']}"}


def test_a_new_run_wakes_every_held_runner(
    client: TestClient, register: Register, spec_body: dict[str, Any]
) -> None:
    alpha, beta = register("alpha"), register("beta")
    url = "/api/v1/runners/{}/wake"
    with (
        client.websocket_connect(url.format(alpha["runner_id"]), headers=_bearer(alpha)) as one,
        client.websocket_connect(url.format(beta["runner_id"]), headers=_bearer(beta)) as two,
    ):
        response = client.post("/api/v1/runs", json=spec_body, headers={"Idempotency-Key": "k1"})
        assert response.status_code == 201, response.text
        assert one.receive_text() == "wake"
        assert two.receive_text() == "wake"


def test_a_runner_holds_only_its_own_wake_socket(client: TestClient, register: Register) -> None:
    alpha, beta = register("alpha"), register("beta")
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(
            f"/api/v1/runners/{alpha['runner_id']}/wake", headers=_bearer(beta)
        ),
    ):
        pass


def test_only_a_write_that_went_through_wakes_the_runners() -> None:
    woken: list[str] = []
    hub = SimpleNamespace(wake_all=lambda: woken.append("wake"))
    app = SimpleNamespace(state=SimpleNamespace(wake_hub=hub))

    def request(method: str, refused: bool = False) -> None:
        call = wake_runners(cast(Request, SimpleNamespace(method=method, app=app)))
        next(call)
        with pytest.raises(ValueError if refused else StopIteration):
            call.throw(ValueError()) if refused else next(call)

    request("GET")
    request("POST", refused=True)
    assert woken == []
    request("DELETE")
    assert woken == ["wake"]
