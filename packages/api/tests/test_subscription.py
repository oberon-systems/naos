"""Claude Code on a subscription: the provider's credential is also the agent's mounted token."""

import logging
import re
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from naos_api.errors import PolicyError
from naos_api.model import ModelPolicyIn, resolve_model_policy

Register = Callable[..., dict[str, str]]
NAME = "claude-token"
MOUNT = "/run/secrets/claude-token"
BUDGET = {"max_input_tokens": 1000, "max_output_tokens": 100}


def _subscription(**values: Any) -> dict[str, Any]:
    return {
        "name": "claude",
        "api": "anthropic",
        "url": "https://api.anthropic.com",
        "credential": NAME,
        "models": ["delta-max"],
        "subscription": True,
    } | values


def _plain(**values: Any) -> dict[str, Any]:
    return {
        "name": "gamma",
        "api": "openai",
        "url": "https://gamma.example.com",
        "credential": "gamma-key",
        "models": ["gamma-mini"],
    } | values


LIST = {"server": "secrets", "tool": "list", "effect": "allow"}


def _grant(name: str) -> dict[str, Any]:
    return {
        "server": "secrets",
        "tool": "get",
        "effect": "allow",
        "arguments": {"name": {"equals": name}},
    }


def _policy(client: TestClient, kind: str, document: dict[str, Any]) -> str:
    answer = client.post("/api/v1/policies", json={"kind": kind, "document": document})
    assert answer.status_code in (200, 201), answer.text
    policy_id: str = answer.json()["id"]
    return policy_id


def _secrets(client: TestClient, mount: str | None = MOUNT) -> None:
    client.post("/api/v1/secrets", json={"name": NAME, "value": "token-alpha", "mount": mount})
    client.post("/api/v1/secrets", json={"name": "gamma-key", "value": "key-gamma"})


def _run(
    client: TestClient,
    spec_body: dict[str, Any],
    grants: list[str],
    harness: str = "claude",
    providers: list[dict[str, Any]] | None = None,
) -> Any:
    model = {"providers": providers or [_subscription(), _plain()]} | BUDGET
    spec_body["model"] = {"policy": _policy(client, "model", model)}
    spec_body["mcp"] = {"policy": _policy(client, "mcp", {"rules": [LIST, *map(_grant, grants)]})}
    spec_body["harness"] = harness
    return client.post("/api/v1/runs", json=spec_body, headers={"Idempotency-Key": "key-1"})


def test_the_mode_is_kept_only_when_set() -> None:
    plain = resolve_model_policy(ModelPolicyIn.model_validate({"providers": [_plain()]} | BUDGET))
    chosen = ModelPolicyIn.model_validate({"providers": [_subscription()]} | BUDGET)

    assert "subscription" not in plain.model_dump(mode="json")["providers"][0]
    assert resolve_model_policy(chosen).model_dump(mode="json")["providers"][0]["subscription"]


@pytest.mark.parametrize(
    "providers",
    [
        [_subscription(api="openai")],
        [_subscription(url="https://models.example.com")],
        [_subscription(url="https://api.anthropic.com.example.com")],
        [_subscription(), _subscription(name="other", models=["delta-mini"], credential="b")],
    ],
)
def test_only_one_anthropic_provider_at_its_own_host_is_a_subscription(
    providers: list[dict[str, Any]],
) -> None:
    with pytest.raises(PolicyError):
        resolve_model_policy(ModelPolicyIn.model_validate({"providers": providers} | BUDGET))


def test_a_port_of_the_anthropic_host_is_allowed() -> None:
    chosen = ModelPolicyIn.model_validate(
        {"providers": [_subscription(url="https://api.anthropic.com:8443")]} | BUDGET
    )
    assert resolve_model_policy(chosen).providers[0].url == "https://api.anthropic.com:8443"


def _runner(client: TestClient, register: Register) -> tuple[str, dict[str, str], str]:
    runner = register()
    bearer = {"Authorization": f"Bearer {runner['token']}"}
    path = f"/api/v1/runners/{runner['runner_id']}"
    client.post(f"{path}/heartbeat", json={"capacity": 1}, headers=bearer)
    return path, bearer, runner["lease_id"]


def _issued(client: TestClient, path: str, bearer: dict[str, str]) -> dict[str, Any]:
    [run] = client.get(f"{path}/runs", headers=bearer).json()["runs"]
    return dict(run)


@pytest.mark.parametrize("grants", [[], [NAME]])
def test_claude_gets_the_token_mounted_by_its_secret_with_or_without_a_grant(
    client: TestClient, register: Register, spec_body: dict[str, Any], grants: list[str]
) -> None:
    _secrets(client)
    created = _run(client, spec_body, grants)
    assert created.status_code == 201, created.text

    run = _issued(client, *_runner(client, register)[:2])

    assert set(run["credentials"]) == {NAME, "gamma-key"}
    assert set(run["secrets"]) == {NAME}
    assert run["mounts"] == {NAME: MOUNT}


@pytest.mark.parametrize(
    ("grants", "harness", "mount", "code"),
    [
        ([NAME, "gamma-key"], "claude", MOUNT, "secret_granted_to_naos"),
        ([], "goose", MOUNT, "subscription_needs_claude"),
        ([], "codex", MOUNT, "subscription_needs_claude"),
        ([], "claude", None, "subscription_token_not_mounted"),
    ],
)
def test_a_refusal_names_its_code_and_an_id_the_log_explains(
    client: TestClient,
    spec_body: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    grants: list[str],
    harness: str,
    mount: str | None,
    code: str,
) -> None:
    _secrets(client, mount)

    with caplog.at_level(logging.INFO, logger="naos_api"):
        refused = _run(client, spec_body, grants, harness)

    assert refused.status_code == 422, refused.text
    body = refused.json()
    assert set(body) == {"error", "error_id"} and body["error"] == code
    assert re.fullmatch(r"[0-9a-f]{32}", body["error_id"])
    assert f"refused {body['error_id']} {code}: " in caplog.text


def test_without_a_subscription_the_old_rule_stays(
    client: TestClient, spec_body: dict[str, Any]
) -> None:
    _secrets(client)

    refused = _run(client, spec_body, [NAME], providers=[_subscription(subscription=False)])

    assert refused.status_code == 422
    assert refused.json()["error"] == "secret_granted_to_naos"


def test_a_started_run_keeps_its_token_mounted_without_a_grant(
    client: TestClient, register: Register, spec_body: dict[str, Any]
) -> None:
    _secrets(client)
    run_id = _run(client, spec_body, [NAME]).json()["id"]
    path, bearer, lease_id = _runner(client, register)
    _issued(client, path, bearer)
    for expected, target in (("PENDING", "STARTING"), ("STARTING", "STARTED")):
        client.post(
            f"{path}/runs/{run_id}/transition",
            json={"lease_id": lease_id, "expected": expected, "target": target},
            headers=bearer,
        )
    ungranted = _policy(client, "mcp", {"rules": [LIST]})

    changed = client.post(
        f"/api/v1/runs/{run_id}/policies", json={"kind": "mcp", "policy_id": ungranted}
    )

    assert changed.status_code == 200, changed.text
    run = _issued(client, path, bearer)
    assert set(run["secrets"]) == {NAME}
    assert run["mounts"] == {NAME: MOUNT}
