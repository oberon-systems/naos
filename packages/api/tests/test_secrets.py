from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlmodel import Session, select

from naos_api.models import AuditEvent

VALUE = "secret-alpha-value"
ROTATED = "secret-alpha-rotated"
DAY = 86_400
Register = Callable[..., dict[str, str]]


def _secret(client: TestClient, name: str, value: str = VALUE, **fields: Any) -> dict[str, Any]:
    response = client.post("/api/v1/secrets", json={"name": name, "value": value, **fields})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def _names(client: TestClient, **params: Any) -> list[str]:
    return [row["name"] for row in client.get("/api/v1/secrets", params=params).json()]


def _mcp_policy(client: TestClient, mcp_body: dict[str, Any]) -> str:
    policy_id: str = client.post(
        "/api/v1/policies", json={"kind": "mcp", "document": mcp_body}
    ).json()["id"]
    return policy_id


def _issue(
    client: TestClient, register: Register, spec_body: dict[str, Any], policy_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    spec_body["mcp"] = {"policy": policy_id}
    run: dict[str, Any] = client.post(
        "/api/v1/runs", json=spec_body, headers={"Idempotency-Key": "key-1"}
    ).json()
    runner = register()
    bearer = {"Authorization": f"Bearer {runner['token']}"}
    client.post(
        f"/api/v1/runners/{runner['runner_id']}/heartbeat", json={"capacity": 1}, headers=bearer
    )
    desired = client.get(f"/api/v1/runners/{runner['runner_id']}/runs", headers=bearer).json()
    credentials: dict[str, Any] = desired["runs"][0]["credentials"]
    return run, credentials


def test_list_filters_by_state_and_query(client: TestClient, clock: Callable[[], int]) -> None:
    now = clock()
    _secret(client, "alpha-token")
    _secret(client, "beta-token", expires_at=now + 30 * DAY)
    _secret(client, "gamma-token", expires_at=now + DAY)
    _secret(client, "delta-token", expires_at=now)

    rows = {row["name"]: row["state"] for row in client.get("/api/v1/secrets").json()}

    assert rows == {
        "alpha-token": "valid",
        "beta-token": "valid",
        "delta-token": "expired",
        "gamma-token": "expiring",
    }
    assert _names(client, state="expiring") == ["gamma-token"]
    assert _names(client, q="BETA") == ["beta-token"]
    assert client.get("/api/v1/secrets", params={"state": "stale"}).status_code == 422


def test_usage_names_the_registry_server(client: TestClient, mcp_body: dict[str, Any]) -> None:
    _secret(client, "alpha-token")
    _secret(client, "beta-token")
    server_id = client.get("/api/v1/mcp-servers/alpha").json()["id"]

    [row] = client.get("/api/v1/secrets", params={"used": True}).json()

    assert row["name"] == "alpha-token"
    assert row["named_by"] == [{"kind": "reg", "id": server_id, "server": "alpha"}]
    assert row["held_by"] == []
    assert _names(client, used=False) == ["beta-token"]
    assert _names(client, q=server_id) == ["alpha-token"]


def test_a_run_holds_what_was_issued_until_it_stops(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    mcp_body: dict[str, Any],
) -> None:
    _secret(client, "alpha-token")
    run, _ = _issue(client, register, spec_body, _mcp_policy(client, mcp_body))

    detail = client.get("/api/v1/secrets/alpha-token").json()

    assert detail["held_by"] == [
        {"run_id": run["id"], "seq": run["seq"], "status": "PENDING", "profile_id": None}
    ]
    assert [use["run_id"] for use in detail["runs"]] == [run["id"]]
    assert detail["runs"][0]["issued"] == 1

    client.post(f"/api/v1/runs/{run['id']}/stop")
    detail = client.get("/api/v1/secrets/alpha-token").json()

    assert detail["held_by"] == []
    assert detail["runs"][0]["status"] == "CANCELLED"


def test_rotate_keeps_the_name_and_the_next_issue_carries_it(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    mcp_body: dict[str, Any],
    clock: Callable[[], int],
) -> None:
    created = _secret(client, "alpha-token")

    rotated = client.post("/api/v1/secrets/alpha-token/rotate", json={"value": ROTATED})
    _, credentials = _issue(client, register, spec_body, _mcp_policy(client, mcp_body))

    assert rotated.status_code == 200
    assert rotated.json()["id"] == created["id"]
    assert rotated.json()["rotated_at"] == clock()
    assert ROTATED not in rotated.text
    assert credentials["alpha-token"]["value"] == ROTATED
    missing = client.post("/api/v1/secrets/beta-token/rotate", json={"value": ROTATED})
    assert missing.status_code == 404


def test_patch_changes_the_expiry_only(client: TestClient, clock: Callable[[], int]) -> None:
    _secret(client, "alpha-token")
    until = clock() + DAY

    dated = client.patch("/api/v1/secrets/alpha-token", json={"expires_at": until})
    cleared = client.patch("/api/v1/secrets/alpha-token", json={"expires_at": None})

    assert dated.json()["expires_at"] == until
    assert dated.json()["state"] == "expiring"
    assert cleared.json()["expires_at"] is None
    assert client.patch("/api/v1/secrets/alpha-token", json={}).status_code == 422
    assert client.patch("/api/v1/secrets/alpha-token", json={"value": ROTATED}).status_code == 422
    trail = client.get("/api/v1/audit", params={"event": "secret_expiry_changed"}).json()
    assert [row["data"] for row in trail] == [
        {"name": "alpha-token", "from": None, "to": until},
        {"name": "alpha-token", "from": until, "to": None},
    ]


def test_delete_is_refused_while_named(client: TestClient, mcp_body: dict[str, Any]) -> None:
    _secret(client, "alpha-token")
    server_id = client.get("/api/v1/mcp-servers/alpha").json()["id"]

    refused = client.delete("/api/v1/secrets/alpha-token")

    assert refused.status_code == 409
    assert f"{server_id} (server alpha)" in refused.json()["detail"]
    assert client.get("/api/v1/secrets/alpha-token").status_code == 200
    [event] = client.get("/api/v1/audit", params={"event": "secret_delete_refused"}).json()
    assert event["data"] == {"name": "alpha-token", "named_by": 1, "held_by": []}


def test_a_model_provider_names_its_credential(
    client: TestClient, model_body: dict[str, Any]
) -> None:
    _secret(client, "alpha-key")
    _secret(client, "beta-key")
    body = {"kind": "model", "name": "model_alpha", "document": model_body}
    policy_id = client.post("/api/v1/policies", json=body).json()["id"]

    row = client.get("/api/v1/secrets/beta-key").json()
    refused = client.delete("/api/v1/secrets/beta-key")

    assert row["named_by"] == [{"kind": "model", "id": policy_id, "server": "beta"}]
    assert refused.status_code == 409
    assert "model_alpha (provider beta)" in refused.json()["detail"]


def test_delete_of_an_unused_secret(client: TestClient) -> None:
    _secret(client, "alpha-token")

    assert client.delete("/api/v1/secrets/alpha-token").status_code == 204
    assert client.get("/api/v1/secrets/alpha-token").status_code == 404
    assert client.delete("/api/v1/secrets/alpha-token").status_code == 404
    assert _names(client) == []


def test_multi_line_value_is_accepted(client: TestClient) -> None:
    value = '{\n  "type": "service_account",\n  "project_id": "alpha"\n}'

    assert client.post("/api/v1/secrets", json={"name": "alpha", "value": value}).status_code == 201


@pytest.mark.parametrize("value", [" \n\t", "a\x00b", "x" * 8193])
def test_bad_value_is_unprocessable(client: TestClient, value: str) -> None:
    _secret(client, "alpha-token")

    assert client.post("/api/v1/secrets", json={"name": "beta", "value": value}).status_code == 422
    rotate = client.post("/api/v1/secrets/alpha-token/rotate", json={"value": value})
    assert rotate.status_code == 422


def test_audit_by_secret_holds_its_events_and_issues(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    mcp_body: dict[str, Any],
) -> None:
    _secret(client, "alpha-token")
    _secret(client, "alpha-token2")
    run, _ = _issue(client, register, spec_body, _mcp_policy(client, mcp_body))
    client.post("/api/v1/secrets/alpha-token/rotate", json={"value": ROTATED})

    trail = client.get("/api/v1/audit", params={"secret": "alpha-token"}).json()

    assert [row["event"] for row in trail] == [
        "secret_created",
        "credentials_issued",
        "secret_rotated",
    ]
    assert trail[1]["run_id"] == run["id"]
    assert client.get("/api/v1/audit", params={"secret": "alpha_token"}).json() == []


def test_no_response_or_audit_row_carries_a_value(
    client: TestClient, session: Session, mcp_body: dict[str, Any]
) -> None:
    texts = [
        client.post("/api/v1/secrets", json={"name": "alpha-token", "value": VALUE}).text,
        client.post("/api/v1/secrets/alpha-token/rotate", json={"value": ROTATED}).text,
        client.patch("/api/v1/secrets/alpha-token", json={"expires_at": None}).text,
        client.get("/api/v1/secrets").text,
        client.get("/api/v1/secrets/alpha-token").text,
    ]
    _mcp_policy(client, mcp_body)
    texts.append(client.delete("/api/v1/secrets/alpha-token").text)
    texts.append(client.get("/api/v1/audit", params={"secret": "alpha-token"}).text)
    rows = session.exec(select(AuditEvent)).all()

    for text in texts + [str(row.data) for row in rows]:
        assert VALUE not in text
        assert ROTATED not in text


GRANT = {
    "rules": [
        {"server": "secrets", "tool": "list", "effect": "allow"},
        {
            "server": "secrets",
            "tool": "get",
            "effect": "allow",
            "arguments": {"name": {"equals": "agent-key"}},
        },
        {
            "server": "secrets",
            "tool": "get",
            "effect": "allow",
            "arguments": {"name": {"equals": "gone-key"}},
        },
        {"server": "alpha", "tool": "search", "effect": "allow"},
    ]
}


def test_a_granted_secret_is_issued_apart_from_the_credentials(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    mcp_body: dict[str, Any],
    clock: Callable[[], int],
) -> None:
    _secret(client, "alpha-token")
    _secret(client, "agent-key", "secret-agent-value")
    _secret(client, "gone-key", expires_at=clock())
    _secret(client, "other-key")
    policy_id = _mcp_policy(client, GRANT)
    spec_body["mcp"] = {"policy": policy_id}
    run = client.post("/api/v1/runs", json=spec_body, headers={"Idempotency-Key": "key-1"}).json()
    runner = register()
    bearer = {"Authorization": f"Bearer {runner['token']}"}
    path = f"/api/v1/runners/{runner['runner_id']}"
    client.post(f"{path}/heartbeat", json={"capacity": 1}, headers=bearer)

    [desired] = client.get(f"{path}/runs", headers=bearer).json()["runs"]

    assert desired["policies"]["mcp"]["secrets"] == ["agent-key", "gone-key"]
    assert set(desired["credentials"]) == {"alpha-token"}
    assert set(desired["secrets"]) == {"agent-key"}
    assert desired["secrets"]["agent-key"]["value"] == "secret-agent-value"
    assert run["mcp_document"]["secrets"] == ["agent-key", "gone-key"]
    assert "secret-agent-value" not in str(run)
    [event] = client.get("/api/v1/audit", params={"event": "credentials_issued"}).json()
    assert event["data"]["names"] == ["agent-key", "alpha-token"]
    held = client.get("/api/v1/secrets/agent-key").json()
    assert [holder["run_id"] for holder in held["held_by"]] == [run["id"]]
    assert held["named_by"] == [{"kind": "grant", "id": policy_id, "server": None}]


def test_a_granted_secret_cannot_be_deleted(client: TestClient, mcp_body: dict[str, Any]) -> None:
    _secret(client, "agent-key")
    policy_id = _mcp_policy(client, GRANT)

    refused = client.delete("/api/v1/secrets/agent-key")

    assert refused.status_code == 409
    assert f"{policy_id} (granted to agents)" in refused.json()["detail"]
    assert _names(client, q=policy_id) == ["agent-key"]


def _get(name: str) -> dict[str, Any]:
    return {
        "server": "secrets",
        "tool": "get",
        "effect": "allow",
        "arguments": {"name": {"equals": name}},
    }


@pytest.mark.parametrize("name", ["alpha-token", "gamma-key"])
def test_a_run_cannot_grant_a_credential_naos_uses_itself(
    client: TestClient, spec_body: dict[str, Any], mcp_body: dict[str, Any], name: str
) -> None:
    _secret(client, "alpha-token")
    _secret(client, "gamma-key")
    rules = [{"server": "alpha", "tool": "search", "effect": "allow"}, _get(name)]
    spec_body["mcp"] = {"policy": _mcp_policy(client, {"rules": rules})}

    refused = client.post("/api/v1/runs", json=spec_body, headers={"Idempotency-Key": "key-1"})

    assert refused.status_code == 422
    assert refused.json()["error"] == "secret_granted_to_naos"


@pytest.mark.parametrize("value", ["canary-alpha\u0001", "canary-alpha-" + "x" * 8192])
def test_a_refused_value_is_never_echoed(client: TestClient, value: str) -> None:
    created = client.post("/api/v1/secrets", json={"name": "alpha-token", "value": value})
    _secret(client, "beta-token")
    rotated = client.post("/api/v1/secrets/beta-token/rotate", json={"value": value})

    for answer in (created, rotated):
        assert answer.status_code == 422
        assert "canary" not in answer.text
        assert answer.json()["detail"][0]["loc"][-1] == "value"


GUEST_FILE = "/home/naos/.alpha/token.json"


def _mount(client: TestClient, name: str, mount: Any) -> Response:
    answer: Response = client.put(f"/api/v1/secrets/{name}/mount", json={"mount": mount})
    return answer


def test_a_secret_is_not_mounted_unless_it_has_a_path(client: TestClient) -> None:
    plain = _secret(client, "alpha-key")
    mounted = _secret(client, "beta-key", mount="/run/secrets/beta")

    assert plain["mount"] is None
    assert mounted["mount"] == "/run/secrets/beta"
    assert client.get("/api/v1/secrets/beta-key").json()["mount"] == "/run/secrets/beta"
    assert [row["mount"] for row in client.get("/api/v1/secrets").json()] == [
        None,
        "/run/secrets/beta",
    ]


def test_a_mount_is_set_changed_and_removed(client: TestClient) -> None:
    _secret(client, "alpha-key")

    assert _mount(client, "alpha-key", GUEST_FILE).json()["mount"] == GUEST_FILE
    client.post("/api/v1/secrets/alpha-key/rotate", json={"value": ROTATED})
    assert client.get("/api/v1/secrets/alpha-key").json()["mount"] == GUEST_FILE
    assert _mount(client, "alpha-key", None).json()["mount"] is None
    assert _mount(client, "missing", None).status_code == 404
    assert client.put("/api/v1/secrets/alpha-key/mount", json={}).status_code == 422
    trail = client.get("/api/v1/audit", params={"event": "secret_mount_changed"}).json()
    assert [row["data"] for row in trail] == [
        {"name": "alpha-key", "from": None, "to": GUEST_FILE},
        {"name": "alpha-key", "from": GUEST_FILE, "to": None},
    ]


@pytest.mark.parametrize(
    "path",
    [
        "",
        "token",
        "/",
        "/etc/passwd",
        "/run/naos/agent.env",
        "/run/secrets",
        "/run/secrets/",
        "/run/secretsalpha/token",
        "/run/secrets/../naos/agent.env",
        "/run/secrets/./token",
        "/run/secrets//token",
        "/run/secrets/token/",
        "/run/secrets/to ken",
        "/run/secrets/token\n",
        "/run/secrets/" + "a" * 256,
        "/run/secrets/" + "/".join(["alpha"] * 50),
        "/home/naos",
        "/home/beta/token",
        "/home/naos/.profile",
        "/home/naos/.bashrc",
        "/home/naos/.claude.json",
        "/home/naos/.claude/settings.json",
        "/home/naos/.gemini/settings.json",
        "/home/naos/.config/goose/config.yaml",
    ],
)
def test_a_mount_path_outside_the_allowed_set_is_refused(client: TestClient, path: str) -> None:
    body = {"name": "alpha-key", "value": VALUE, "mount": path}
    _secret(client, "beta-key")

    assert client.post("/api/v1/secrets", json=body).status_code == 422
    assert _mount(client, "beta-key", path).status_code == 422
    assert _names(client) == ["beta-key"]
    assert client.get("/api/v1/secrets/beta-key").json()["mount"] is None


def test_a_run_is_told_the_mounts_of_its_granted_secrets_only(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    mcp_body: dict[str, Any],
    clock: Callable[[], int],
) -> None:
    _secret(client, "alpha-token", mount="/run/secrets/naos-own")
    _secret(client, "agent-key", "secret-agent-value", mount=GUEST_FILE)
    _secret(client, "gone-key", expires_at=clock(), mount="/run/secrets/gone")
    _secret(client, "other-key", mount="/run/secrets/other")
    spec_body["mcp"] = {"policy": _mcp_policy(client, GRANT)}
    client.post("/api/v1/runs", json=spec_body, headers={"Idempotency-Key": "key-1"})
    runner = register()
    bearer = {"Authorization": f"Bearer {runner['token']}"}
    path = f"/api/v1/runners/{runner['runner_id']}"
    client.post(f"{path}/heartbeat", json={"capacity": 1}, headers=bearer)

    [desired] = client.get(f"{path}/runs", headers=bearer).json()["runs"]

    assert desired["mounts"] == {"agent-key": GUEST_FILE, "gone-key": "/run/secrets/gone"}
    # A released runner refuses the whole answer over a field it does not know here.
    for issued in (*desired["secrets"].values(), *desired["credentials"].values()):
        assert set(issued) == {"value", "expires_at"}
    _mount(client, "agent-key", None)
    [desired] = client.get(f"{path}/runs", headers=bearer).json()["runs"]
    assert desired["mounts"] == {"gone-key": "/run/secrets/gone"}
    assert set(desired["secrets"]) == {"agent-key"}


def test_a_path_alone_grants_nothing(
    client: TestClient, register: Register, spec_body: dict[str, Any]
) -> None:
    _secret(client, "agent-key", mount=GUEST_FILE)
    client.post("/api/v1/runs", json=spec_body, headers={"Idempotency-Key": "key-1"})
    runner = register()
    bearer = {"Authorization": f"Bearer {runner['token']}"}
    path = f"/api/v1/runners/{runner['runner_id']}"
    client.post(f"{path}/heartbeat", json={"capacity": 1}, headers=bearer)

    [desired] = client.get(f"{path}/runs", headers=bearer).json()["runs"]

    assert desired["mounts"] == {}
    assert desired["secrets"] == {}
