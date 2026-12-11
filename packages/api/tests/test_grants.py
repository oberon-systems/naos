from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from naos_api.clock import now_ts
from naos_api.lifecycle import RunStatus

S = RunStatus
Register = Callable[..., dict[str, str]]
HOST = {"kind": "network", "protocol": "https", "host": "alpha.example.com"}
SEARCH = {"kind": "mcp", "server": "alpha", "tool": "search"}
GREP = {"kind": "shell", "capability": "grep"}
NONE = dict.fromkeys(("protocol", "host", "server", "tool", "capability"))


def _bearer(runner: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {runner['token']}"}


def _desired(client: TestClient, runner: dict[str, str], run_id: str) -> dict[str, Any]:
    response = client.get(f"/api/v1/runners/{runner['runner_id']}/runs", headers=_bearer(runner))
    assert response.status_code == 200, response.text
    found: dict[str, Any] = next(run for run in response.json()["runs"] if run["id"] == run_id)
    return found


@pytest.fixture
def started(
    client: TestClient, register: Register, spec_body: dict[str, Any], mcp_body: dict[str, Any]
) -> tuple[dict[str, str], str]:
    rules = [*mcp_body["rules"], {"server": "grants", "tool": "*", "effect": "allow"}]
    mcp = client.post("/api/v1/policies", json={"kind": "mcp", "document": {"rules": rules}})
    assert mcp.status_code == 201, mcp.text
    body = {**spec_body, "mcp": {"policy": mcp.json()["id"]}}
    created = client.post("/api/v1/runs", json=body, headers={"Idempotency-Key": "key-1"})
    assert created.status_code == 201, created.text
    run_id: str = created.json()["id"]
    runner = register()
    beat = client.post(
        f"/api/v1/runners/{runner['runner_id']}/heartbeat",
        json={"capacity": 1},
        headers=_bearer(runner),
    )
    runner["lease_id"] = beat.json()["lease"]["id"]
    for expected, target in ((S.PENDING, S.STARTING), (S.STARTING, S.STARTED)):
        moved = client.post(
            f"/api/v1/runners/{runner['runner_id']}/runs/{run_id}/transition",
            json={"lease_id": runner["lease_id"], "expected": expected, "target": target},
            headers=_bearer(runner),
        )
        assert moved.status_code == 200, moved.text
    return runner, run_id


def _report(client: TestClient, runner: dict[str, str], *events: dict[str, Any]) -> dict[str, Any]:
    response = client.post(
        f"/api/v1/runners/{runner['runner_id']}/events",
        json={"events": list(events)},
        headers=_bearer(runner),
    )
    assert response.status_code == 200, response.text
    answer: dict[str, Any] = response.json()
    return answer


def _asked(
    run_id: str, target: dict[str, Any], reason: str = "to read the alpha docs"
) -> dict[str, Any]:
    return {
        "id": f"evt_{uuid4().hex}",
        "at": now_ts(),
        "event": "grant_requested",
        "run_id": run_id,
        "grant_id": f"grant_{uuid4().hex}",
        **NONE,
        **target,
        "reason": reason,
    }


def _ask(client: TestClient, started: tuple[dict[str, str], str], target: dict[str, Any]) -> str:
    runner, run_id = started
    event = _asked(run_id, target)
    _report(client, runner, event)
    grant_id: str = event["grant_id"]
    return grant_id


def _grants(client: TestClient, run_id: str) -> dict[str, dict[str, Any]]:
    response = client.get(f"/api/v1/runs/{run_id}/grants")
    assert response.status_code == 200, response.text
    return {grant["id"]: grant for grant in response.json()}


def _allow(client: TestClient, run_id: str, grant_id: str, mode: str) -> dict[str, Any]:
    response = client.post(f"/api/v1/runs/{run_id}/grants/{grant_id}/allow", json={"mode": mode})
    assert response.status_code == 200, response.text
    answer: dict[str, Any] = response.json()
    return answer


def _grant_rules(document: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [rule for rule in (document or {"rules": []})["rules"] if "grant" in rule]


def test_a_request_is_filed_once_and_waits(
    client: TestClient, started: tuple[dict[str, str], str]
) -> None:
    runner, run_id = started
    event = _asked(run_id, HOST, "to read\x07 the\x9b \u202ealpha docs")

    _report(client, runner, event)
    _report(client, runner, event | {"id": f"evt_{uuid4().hex}"})

    [grant] = _grants(client, run_id).values()
    assert grant["id"] == event["grant_id"] and grant["seq"] == 1
    assert grant["status"] == "pending" and grant["mode"] is None
    assert grant["target"] == {"protocol": "https", "host": "alpha.example.com"}
    assert grant["reason"] == "to read  the   alpha docs"
    [listed] = [row for row in client.get("/api/v1/runs").json() if row["id"] == run_id]
    assert listed["grants_pending"] == 1
    assert client.get(f"/api/v1/runs/{run_id}").json()["grants_pending"] == 1
    desired = _desired(client, runner, run_id)
    assert [item["status"] for item in desired["grants"]] == ["pending"]
    assert _grant_rules(desired["policies"]["mcp"]) == []


def test_a_host_allowed_once_opens_one_call_and_closes_when_used(
    client: TestClient, started: tuple[dict[str, str], str]
) -> None:
    runner, run_id = started
    grant_id = _ask(client, started, HOST)

    allowed = _allow(client, run_id, grant_id, "once")

    assert allowed["status"] == "allowed" and allowed["decided_by"] == "alpha"
    policies = _desired(client, runner, run_id)["policies"]
    host = {"protocol": "https", "host": "alpha.example.com", "ip": None}
    assert host | {"grant": grant_id, "once": True, "until": None} in policies["network"]["allow"]
    [rule] = _grant_rules(policies["mcp"])
    assert rule["server"] == "network" and rule["tool"] == "http_request"
    assert rule["arguments"] == {"url": {"prefix": "https://alpha.example.com"}}
    assert rule["max_calls"] == 1 and rule["grant"] == grant_id and "until" not in rule
    used = {"id": f"evt_{uuid4().hex}", "at": now_ts(), "event": "grant_used"}
    _report(client, runner, used | {"run_id": run_id, "grant_id": grant_id})
    assert _grants(client, run_id)[grant_id]["status"] == "used"
    assert _desired(client, runner, run_id)["policies"]["network"] is None


def test_a_timed_grant_ends_with_its_window(
    client: TestClient, started: tuple[dict[str, str], str], advance: Callable[[int], None]
) -> None:
    runner, run_id = started
    set_window = client.put("/api/v1/grant-settings", json={"window_minutes": 5})
    assert set_window.json()["window_minutes"] == 5
    grant_id = _ask(client, started, GREP)

    allowed = _allow(client, run_id, grant_id, "timed")

    assert allowed["expires_at"] == allowed["decided_at"] + 300
    policies = _desired(client, runner, run_id)["policies"]
    expires = allowed["expires_at"]
    held = {"capability": "grep", "grant": grant_id, "once": False, "until": expires}
    assert policies["shell"]["grants"] == [held]
    [rule] = _grant_rules(policies["mcp"])
    assert rule["until"] == allowed["expires_at"] and rule["max_calls"] is None
    for _ in range(7):
        advance(43)
        beat = client.post(
            f"/api/v1/runners/{runner['runner_id']}/heartbeat",
            json={"capacity": 1},
            headers=_bearer(runner),
        )
        assert beat.status_code == 200, beat.text
    assert _grants(client, run_id)[grant_id]["status"] == "expired"
    assert _grant_rules(_desired(client, runner, run_id)["policies"]["mcp"]) == []
    events = client.get("/api/v1/audit", params={"event": "grant_expired"}).json()
    assert [event["data"]["grant_id"] for event in events] == [grant_id]


def test_a_server_allowed_for_the_run_comes_with_its_registry_entry(
    client: TestClient, started: tuple[dict[str, str], str]
) -> None:
    runner, run_id = started
    whole = _ask(client, started, {"kind": "mcp", "server": "alpha"})

    _allow(client, run_id, whole, "run")

    mcp = _desired(client, runner, run_id)["policies"]["mcp"]
    [rule] = _grant_rules(mcp)
    assert (rule["server"], rule["tool"], rule["max_calls"]) == ("alpha", "*", None)
    assert [server["name"] for server in mcp["servers"]] == ["alpha"]
    assert mcp["servers"][0]["credential"] == "alpha-token"


def test_an_answered_request_cannot_be_answered_again(
    client: TestClient, started: tuple[dict[str, str], str]
) -> None:
    _, run_id = started
    denied = _ask(client, started, GREP)
    allowed = _ask(client, started, SEARCH)

    assert client.post(f"/api/v1/runs/{run_id}/grants/{denied}/deny").json()["status"] == "denied"
    again = client.post(f"/api/v1/runs/{run_id}/grants/{denied}/allow", json={"mode": "run"})
    assert again.status_code == 409 and again.json()["error"] == "grant_not_pending"
    unopened = client.post(f"/api/v1/runs/{run_id}/grants/{denied}/revoke")
    assert unopened.status_code == 409 and unopened.json()["error"] == "grant_not_active"
    _allow(client, run_id, allowed, "run")
    revoked = client.post(f"/api/v1/runs/{run_id}/grants/{allowed}/revoke")
    assert revoked.json()["status"] == "revoked"
    missing = client.post(f"/api/v1/runs/{run_id}/grants/grant_{'0' * 32}/deny")
    assert missing.status_code == 404 and missing.json()["error"] == "grant_not_found"
    named = {e["event"] for e in client.get("/api/v1/audit", params={"run_id": run_id}).json()}
    assert {"grant_requested", "grant_denied", "grant_allowed", "grant_revoked"} <= named


@pytest.mark.parametrize(
    ("target", "code"),
    [
        ({"kind": "network", "protocol": "https", "host": "192.0.2.10"}, "host_is_address"),
        ({"kind": "network", "protocol": "ftp", "host": "alpha.example.com"}, "grant_invalid"),
        ({"kind": "mcp", "server": "beta"}, "mcp_server_unknown"),
        ({"kind": "mcp", "server": "shell", "tool": "read_file"}, "grant_invalid"),
        ({"kind": "mcp", "server": "alpha", "tool": "drop_*"}, "grant_invalid"),
        ({"kind": "shell", "capability": "exec"}, "grant_invalid"),
        ({"kind": "secret"}, "grant_invalid"),
    ],
)
def test_an_invalid_request_is_refused_with_its_code(
    client: TestClient, started: tuple[dict[str, str], str], target: dict[str, Any], code: str
) -> None:
    _, run_id = started

    grant_id = _ask(client, started, target)

    grant = _grants(client, run_id)[grant_id]
    assert (grant["status"], grant["code"]) == ("refused", code)


def test_a_flood_of_requests_is_refused(
    client: TestClient, started: tuple[dict[str, str], str]
) -> None:
    _, run_id = started
    kept = [_ask(client, started, target) for target in (HOST, SEARCH, GREP)]

    repeated = _ask(client, started, HOST)
    fourth = _ask(client, started, {"kind": "shell", "capability": "git_diff"})

    grants = _grants(client, run_id)
    assert [grants[grant_id]["status"] for grant_id in kept] == ["pending"] * 3
    assert grants[repeated]["code"] == "grant_limit" and grants[fourth]["code"] == "grant_limit"
    client.post(f"/api/v1/runs/{run_id}/grants/{kept[0]}/deny")
    again = _ask(client, started, SEARCH)
    assert _grants(client, run_id)[again]["code"] == "grant_repeated"


def test_a_stopped_run_ends_its_grants(
    client: TestClient, started: tuple[dict[str, str], str]
) -> None:
    _, run_id = started
    pending = _ask(client, started, HOST)
    allowed = _ask(client, started, GREP)
    _allow(client, run_id, allowed, "run")

    assert client.post(f"/api/v1/runs/{run_id}/stop").status_code == 200

    grants = _grants(client, run_id)
    assert grants[pending]["status"] == grants[allowed]["status"] == "expired"
    late = _ask(client, started, SEARCH)
    assert _grants(client, run_id)[late]["code"] == "grant_run_not_started"


def test_another_runner_cannot_file_a_request(
    client: TestClient, started: tuple[dict[str, str], str], register: Register
) -> None:
    _, run_id = started
    other = register("beta")
    event = _asked(run_id, HOST)

    answer = _report(client, other, event)

    assert answer["refused"] == [event["id"]]
    assert _grants(client, run_id) == {}


def test_the_grant_window_is_set_by_a_policy_writer(client: TestClient) -> None:
    assert client.get("/api/v1/grant-settings").json()["window_minutes"] == 60

    refused = client.put("/api/v1/grant-settings", json={"window_minutes": 0})
    changed = client.put("/api/v1/grant-settings", json={"window_minutes": 90})

    assert refused.status_code == 422
    assert changed.json()["window_minutes"] == 90 and changed.json()["updated_by"] == "alpha"
    [event] = client.get("/api/v1/audit", params={"event": "grant_settings_changed"}).json()
    assert event["data"] == {"window_minutes": 90, "was": 60}
