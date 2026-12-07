import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from naos_api.models import AuditEvent

Register = Callable[..., dict[str, str]]
ALPHA_VALUE = "alpha-secret-value"


def _bearer(runner: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {runner['token']}"}


def _server(client: TestClient) -> None:
    client.post("/api/v1/secrets", json={"name": "alpha-token", "value": ALPHA_VALUE})
    body = {"name": "alpha", "url": "http://127.0.0.1:3000/mcp", "credential": "alpha-token"}
    assert client.post("/api/v1/mcp-servers", json=body).status_code == 201


def _tools(client: TestClient) -> dict[str, Any]:
    response = client.get("/api/v1/mcp-servers/alpha/tools")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def test_a_runner_lists_the_tools_and_the_api_keeps_them(
    client: TestClient, register: Register, session: Session
) -> None:
    _server(client)
    runner = register()
    listed = [
        {"name": "drop_plan", "description": "Drop a plan\n  and its prompts", "x": 1},
        {"name": "bad name", "description": "refused"},
        {"name": "save_plan"},
    ]

    url = f"/api/v1/runners/{runner['runner_id']}/content"
    with (
        client.websocket_connect(url, headers=_bearer(runner)) as held,
        ThreadPoolExecutor() as pool,
    ):
        asked = pool.submit(_tools, client)
        ask = json.loads(held.receive_text())
        data = json.dumps(listed).encode()
        held.send_bytes(ask["id"].to_bytes(8, "big") + len(data).to_bytes(8, "big") + data)
        live = asked.result(timeout=10)
    kept = _tools(client)

    assert ask["tools"]["server"]["url"] == "http://127.0.0.1:3000/mcp"
    assert ask["tools"]["credential"] == ALPHA_VALUE
    tools = [
        {"name": "drop_plan", "description": "Drop a plan and its prompts"},
        {"name": "save_plan", "description": ""},
    ]
    assert live["tools"] == tools and live["live"] is True
    assert live["runner_id"] == runner["runner_id"]
    assert kept["tools"] == tools and kept["live"] is False
    events = session.exec(select(AuditEvent).where(AuditEvent.event == "mcp_tools_listed")).all()
    assert [event.data for event in events] == [{"name": "alpha", "tools": 2}]


def test_without_a_runner_nothing_is_listed_yet(client: TestClient) -> None:
    _server(client)

    assert _tools(client) == {
        "server": "alpha",
        "tools": [],
        "runner_id": None,
        "listed_at": None,
        "live": False,
        "failure": None,
    }


def test_an_unknown_server_has_no_tools(client: TestClient) -> None:
    assert client.get("/api/v1/mcp-servers/beta/tools").status_code == 404


def test_a_runner_that_fails_to_list_is_named_with_its_error(
    client: TestClient, register: Register
) -> None:
    _server(client)
    runner = register()

    url = f"/api/v1/runners/{runner['runner_id']}/content"
    with (
        client.websocket_connect(url, headers=_bearer(runner)) as held,
        ThreadPoolExecutor() as pool,
    ):
        asked = pool.submit(_tools, client)
        ask = json.loads(held.receive_text())
        held.send_text(json.dumps({"id": ask["id"], "error": "tools_failed", "error_id": "ab12"}))
        listed = asked.result(timeout=10)

    assert listed["tools"] == [] and listed["live"] is False
    assert listed["failure"] == (
        f"runner {runner['runner_id']}: the server did not list its tools (error ab12)"
    )
