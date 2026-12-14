"""Remote A2A agents: the registry, their cards, the a2a policies and Runs that name them."""

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, col, select

from naos_api.models import AuditEvent, RunA2a

Register = Callable[..., dict[str, str]]
VALUE = "alpha-agent-value"
CARD_URL = "https://agents.example.com/.well-known/agent-card.json"
DIGEST = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
KEY = {"Idempotency-Key": "key-1"}


def _bearer(runner: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {runner['token']}"}


def _agent(client: TestClient, name: str = "alpha", **body: Any) -> httpx.Response:
    client.post("/api/v1/secrets", json={"name": f"{name}-token", "value": VALUE})
    entry = {"name": name, "card_url": CARD_URL, "credential": f"{name}-token"} | body
    response: httpx.Response = client.post("/api/v1/a2a-agents", json=entry)
    return response


def _policy(client: TestClient, *peers: dict[str, Any]) -> httpx.Response:
    document = {"peers": list(peers)}
    response: httpx.Response = client.post(
        "/api/v1/policies", json={"kind": "a2a", "document": document}
    )
    return response


def _events(session: Session, event: str) -> list[dict[str, Any]]:
    rows = session.exec(select(AuditEvent).where(col(AuditEvent.event) == event)).all()
    return [row.data for row in rows]


def _fetch(
    client: TestClient, register: Register, answer: dict[str, Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A runner fetches the card of alpha and answers it; returns what it was asked and the view."""
    answer = answer or {
        "card": {"name": "Alpha", "skills": [{"id": "search"}]},
        "digest": DIGEST,
        "interface_url": "https://agents.example.com/a2a",
        "problem": None,
    }
    runner = register()
    url = f"/api/v1/runners/{runner['runner_id']}/content"
    with (
        client.websocket_connect(url, headers=_bearer(runner)) as held,
        ThreadPoolExecutor() as pool,
    ):
        fetched = pool.submit(client.post, "/api/v1/a2a-agents/alpha/card")
        ask = json.loads(held.receive_text())
        data = json.dumps(answer).encode()
        held.send_bytes(ask["id"].to_bytes(8, "big") + len(data).to_bytes(8, "big") + data)
        response = fetched.result(timeout=10)
    assert response.status_code == 200, response.text
    view: dict[str, Any] = response.json()
    return ask, view


def _pinned(client: TestClient, register: Register) -> None:
    assert _agent(client).status_code == 201
    _fetch(client, register)
    pinned = client.post("/api/v1/a2a-agents/alpha/pin", json={"digest": DIGEST})
    assert pinned.status_code == 200, pinned.text


def test_an_agent_is_registered_listed_and_read(client: TestClient, session: Session) -> None:
    created = _agent(client, card_url="https://Agents.Example.com:443/.well-known/agent-card.json")

    assert created.status_code == 201, created.text
    view = created.json()
    assert view["id"].startswith("a2aagt_")
    assert view["card_url"] == CARD_URL
    assert (view["auth"], view["header"], view["credential"]) == ("bearer", None, "alpha-token")
    assert (view["timeout_seconds"], view["max_calls_per_minute"]) == (30, 60)
    assert view["max_input_bytes"] == 64 * 1024
    assert view["card_digest"] is None and view["pinned_at"] is None
    assert [agent["name"] for agent in client.get("/api/v1/a2a-agents").json()] == ["alpha"]
    assert client.get("/api/v1/a2a-agents/alpha").json()["id"] == view["id"]
    assert _agent(client).json()["error"] == "a2a_agent_name_taken"
    assert client.get("/api/v1/a2a-agents/beta").json()["error"] == "a2a_agent_not_found"
    assert _events(session, "a2a_agent_registered") == [{"name": "alpha"}]


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"auth": "header"}, "a2a_header_missing"),
        ({"auth": "header", "header": "X-Key", "credential": None}, "a2a_header_missing"),
        ({"header": "X-Key"}, "a2a_header_unused"),
        ({"auth": "header", "header": "Host"}, "a2a_header_reserved"),
        ({"card_url": "http://agents.example.com/card"}, "url_plain_http_invalid"),
        ({"card_url": "ftp://agents.example.com/card"}, "url_not_https"),
        ({"name": "Alpha"}, None),
        ({"timeout_seconds": 46}, None),
        ({"max_input_bytes": 100}, None),
    ],
)
def test_a_bad_agent_is_refused(client: TestClient, body: dict[str, Any], code: str | None) -> None:
    refused = _agent(client, **body)

    assert refused.status_code == 422
    assert refused.json().get("error") == code


def test_a_header_credential_and_a_local_agent_are_taken(client: TestClient) -> None:
    created = _agent(
        client, card_url="http://127.0.0.1:8740/card", auth="header", header="X-Api-Key"
    )

    assert created.status_code == 201, created.text
    assert created.json()["card_url"] == "http://127.0.0.1:8740/card"
    assert created.json()["header"] == "X-Api-Key"


def test_a_runner_fetches_the_card_and_the_operator_pins_it(
    client: TestClient, register: Register, session: Session
) -> None:
    assert _agent(client).status_code == 201
    assert client.get("/api/v1/a2a-agents/alpha/card").json()["card"] is None

    ask, view = _fetch(client, register)
    kept = client.get("/api/v1/a2a-agents/alpha/card").json()
    pinned = client.post("/api/v1/a2a-agents/alpha/pin", json={"digest": DIGEST})

    assert ask["a2a_card"]["agent"]["card_url"] == CARD_URL
    assert ask["a2a_card"]["credential"] == VALUE
    assert view["card"]["name"] == "Alpha" and view["live"] is True
    assert (view["digest"], view["pinned_digest"]) == (DIGEST, None)
    assert view["interface_url"] == "https://agents.example.com/a2a"
    assert kept["digest"] == DIGEST and kept["live"] is False
    assert pinned.status_code == 200, pinned.text
    assert pinned.json()["card_digest"] == DIGEST
    assert pinned.json()["interface_url"] == "https://agents.example.com/a2a"
    assert _events(session, "a2a_agent_card_fetched")[0]["digest"] == DIGEST
    assert _events(session, "a2a_agent_card_pinned") == [{"name": "alpha", "digest": DIGEST}]


def test_a_card_whose_interface_is_elsewhere_cannot_be_pinned(
    client: TestClient, register: Register
) -> None:
    assert _agent(client).status_code == 201
    answer = {"card": {}, "digest": DIGEST, "interface_url": "https://beta.example.com/a2a"}

    _, view = _fetch(client, register, answer)
    refused = client.post("/api/v1/a2a-agents/alpha/pin", json={"digest": DIGEST})

    assert view["interface_url"] is None
    assert view["problem"] == "the card's JSON-RPC interface is on another host"
    assert refused.json()["error"] == "a2a_card_unusable"


def test_only_the_card_read_is_pinned(client: TestClient, register: Register) -> None:
    assert _agent(client).status_code == 201
    missing = client.post("/api/v1/a2a-agents/alpha/pin", json={"digest": DIGEST})
    _fetch(client, register)

    changed = client.post("/api/v1/a2a-agents/alpha/pin", json={"digest": OTHER})

    assert missing.json()["error"] == "a2a_card_missing"
    assert changed.json()["error"] == "a2a_card_changed"


def test_a_new_card_url_drops_the_pin(client: TestClient, register: Register) -> None:
    _pinned(client, register)

    patched = client.patch(
        "/api/v1/a2a-agents/alpha", json={"card_url": "https://beta.example.com/card"}
    )
    limits = client.patch("/api/v1/a2a-agents/alpha", json={"timeout_seconds": 10})

    assert patched.status_code == 200, patched.text
    assert patched.json()["card_digest"] is None and patched.json()["interface_url"] is None
    assert client.get("/api/v1/a2a-agents/alpha/card").json()["card"] is None
    assert limits.json()["timeout_seconds"] == 10
    empty = client.patch("/api/v1/a2a-agents/alpha", json={})
    assert empty.json()["error"] == "a2a_agent_change_empty"


def test_an_a2a_policy_names_registered_agents(client: TestClient) -> None:
    unknown = _policy(client, {"name": "alpha", "agent": "alpha"})
    _agent(client)

    created = _policy(client, {"name": "alpha", "agent": "alpha"})

    assert unknown.json()["error"] == "a2a_agent_unknown"
    assert created.status_code == 201, created.text
    assert created.json()["document"]["peers"] == [{"name": "alpha", "agent": "alpha"}]
    assert client.get("/api/v1/a2a-agents/alpha").json()["policies"] == [created.json()["id"]]


@pytest.mark.parametrize(
    ("peers", "code"),
    [
        ([{"name": "alpha", "agent": "alpha", "skills": ["exec"]}], None),
        ([{"name": "alpha"}], None),
        (
            [{"name": "alpha", "agent": "alpha"}, {"name": "alpha", "agent": "alpha"}],
            "a2a_peer_repeated",
        ),
        ([{"name": f"p{i}", "agent": "alpha"} for i in range(9)], "a2a_agents_too_many"),
    ],
)
def test_a_bad_agent_peer_is_refused(
    client: TestClient, peers: list[dict[str, Any]], code: str | None
) -> None:
    _agent(client)

    refused = _policy(client, *peers)

    assert refused.status_code == 422
    assert refused.json().get("error") == code


def _run(client: TestClient, spec_body: dict[str, Any], policy: str) -> httpx.Response:
    response: httpx.Response = client.post(
        "/api/v1/runs", json={**spec_body, "a2a": {"policy": policy}}, headers=KEY
    )
    return response


def test_a_run_needs_a_pinned_enabled_agent(
    client: TestClient, register: Register, spec_body: dict[str, Any]
) -> None:
    _agent(client)
    policy = _policy(client, {"name": "alpha", "agent": "alpha"}).json()["id"]
    unpinned = _run(client, spec_body, policy)
    _fetch(client, register)
    client.post("/api/v1/a2a-agents/alpha/pin", json={"digest": DIGEST})
    client.post("/api/v1/a2a-agents/alpha/disable")

    disabled = _run(client, spec_body, policy)

    assert unpinned.json()["error"] == "a2a_agent_unpinned"
    assert disabled.json()["error"] == "a2a_agent_disabled"


def test_a_run_holds_the_pinned_agent_and_its_runner_gets_the_credential(
    client: TestClient, register: Register, spec_body: dict[str, Any], session: Session
) -> None:
    _pinned(client, register)
    policy = _policy(client, {"name": "alpha", "agent": "alpha"}).json()["id"]

    created = _run(client, spec_body, policy)
    runner = register()
    bearer = _bearer(runner)
    client.post(
        f"/api/v1/runners/{runner['runner_id']}/heartbeat", json={"capacity": 1}, headers=bearer
    )
    [desired] = client.get(f"/api/v1/runners/{runner['runner_id']}/runs", headers=bearer).json()[
        "runs"
    ]

    assert created.status_code == 201, created.text
    [peer] = desired["policies"]["a2a"]["peers"]
    assert peer == {
        "name": "alpha",
        "agent": "alpha",
        "card_url": CARD_URL,
        "card_digest": DIGEST,
        "interface_url": "https://agents.example.com/a2a",
        "credential": "alpha-token",
        "auth": "bearer",
        "header": None,
        "timeout_seconds": 30,
        "max_calls_per_minute": 60,
        "max_input_bytes": 64 * 1024,
    }
    assert desired["credentials"]["alpha-token"]["value"] == VALUE
    assert "alpha-token" not in desired["secrets"]
    assert desired["sandbox"] is None
    [held] = client.get("/api/v1/a2a-agents/alpha").json()["runs"]
    assert (held["run_id"], held["current"]) == (created.json()["id"], True)
    assert session.get(RunA2a, created.json()["id"]) is not None


def test_the_agent_credential_is_never_granted_to_the_agent(
    client: TestClient, register: Register, spec_body: dict[str, Any]
) -> None:
    _pinned(client, register)
    a2a = _policy(client, {"name": "alpha", "agent": "alpha"}).json()["id"]
    grant = {"server": "secrets", "tool": "get", "effect": "allow"}
    rules = [grant | {"arguments": {"name": {"equals": "alpha-token"}}}]
    document = {"rules": rules}
    mcp = client.post("/api/v1/policies", json={"kind": "mcp", "document": document}).json()["id"]

    refused = client.post(
        "/api/v1/runs",
        json={**spec_body, "a2a": {"policy": a2a}, "mcp": {"policy": mcp}},
        headers=KEY,
    )

    assert refused.json()["error"] == "secret_granted_to_naos"


def test_disabling_an_agent_strips_it_from_pending_runs(
    client: TestClient, register: Register, spec_body: dict[str, Any], session: Session
) -> None:
    _pinned(client, register)
    policy = _policy(client, {"name": "alpha", "agent": "alpha"}).json()["id"]
    run_id = _run(client, spec_body, policy).json()["id"]

    disabled = client.post("/api/v1/a2a-agents/alpha/disable")
    enabled = client.post("/api/v1/a2a-agents/alpha/enable")

    assert disabled.json()["disabled_at"] is not None
    assert enabled.json()["disabled_at"] is None
    held = session.get(RunA2a, run_id)
    assert held is not None and held.document["peers"] == []
    assert _events(session, "a2a_agent_disabled") == [{"name": "alpha", "runs": 1}]


def _started(
    client: TestClient, register: Register, spec_body: dict[str, Any], policy: str | None
) -> tuple[dict[str, str], str]:
    body = {**spec_body, "a2a": {"policy": policy}} if policy else spec_body
    created = client.post("/api/v1/runs", json=body, headers=KEY)
    assert created.status_code == 201, created.text
    run_id: str = created.json()["id"]
    runner = register()
    path = f"/api/v1/runners/{runner['runner_id']}"
    beat = client.post(f"{path}/heartbeat", json={"capacity": 1}, headers=_bearer(runner))
    lease = beat.json()["lease"]["id"]
    client.get(f"{path}/runs", headers=_bearer(runner))
    for expected, target in (("PENDING", "STARTING"), ("STARTING", "STARTED")):
        moved = client.post(
            f"{path}/runs/{run_id}/transition",
            json={"lease_id": lease, "expected": expected, "target": target},
            headers=_bearer(runner),
        )
        assert moved.status_code == 200, moved.text
    return runner, run_id


def test_a_started_run_takes_an_a2a_policy(
    client: TestClient, register: Register, spec_body: dict[str, Any], session: Session
) -> None:
    _pinned(client, register)
    policy = _policy(client, {"name": "alpha", "agent": "alpha"}).json()["id"]
    runner, run_id = _started(client, register, spec_body, None)

    changed = client.post(
        f"/api/v1/runs/{run_id}/policies", json={"kind": "a2a", "policy_id": policy}
    )
    bearer = _bearer(runner)
    [desired] = client.get(f"/api/v1/runners/{runner['runner_id']}/runs", headers=bearer).json()[
        "runs"
    ]
    edited = client.post(
        f"/api/v1/runs/{run_id}/policies",
        json={"kind": "a2a", "document": {"peers": [{"name": "beta", "agent": "alpha"}]}},
    )

    assert changed.status_code == 200, changed.text
    assert (
        desired["policies"]["a2a"]["peers"][0]["interface_url"] == "https://agents.example.com/a2a"
    )
    assert "alpha-token" in desired["credentials"]
    assert edited.status_code == 200, edited.text
    held = session.get(RunA2a, run_id)
    assert held is not None and held.policy_id is None
    assert held.document["peers"][0]["name"] == "beta"
    history = edited.json()["policy_history"]
    assert [(item["kind"], item["previous_id"], item["policy_id"]) for item in history] == [
        ("a2a", None, policy),
        ("a2a", policy, None),
    ]
