"""The agents an image carries, read from its build manifest, and the model each starts on."""

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, inspect, select

from naos_api.db import Database
from naos_api.images.service import DEPENDENTS
from naos_api.models import ImageCheckpoint, ImageConsole, ImageHarness

HEX = "d" * 64
DIGEST = f"sha256:{HEX}"
URL = "https://images.example.com/naos-agents-2.0.0.qcow2"
KEY = {"Idempotency-Key": "key-1"}
AGENTS = [
    {"name": "goose", "title": "Goose", "apis": ["openai", "anthropic", "gemini"]},
    {"name": "codex", "title": "Codex", "apis": ["openai"]},
    {"name": "claude", "title": "Claude Code", "apis": ["anthropic"], "subscription": True},
]
MANIFEST = {"sha256": HEX, "agents": AGENTS}
BUDGET = {"max_input_tokens": 1000, "max_output_tokens": 100}
OPENAI = {
    "name": "alpha",
    "api": "openai",
    "url": "https://alpha.example.com",
    "credential": "alpha-key",
    "models": ["alpha-mini", "alpha-large"],
}
ANTHROPIC = {
    "name": "beta",
    "api": "anthropic",
    "url": "https://beta.example.com",
    "credential": "beta-key",
    "models": ["beta-pro"],
}


def _register(client: TestClient, image_id: str = "image_beta", **body: Any) -> httpx.Response:
    entry = {"id": image_id, "version": "2.0.0", "digest": DIGEST, "url": URL} | body
    response: httpx.Response = client.post("/api/v1/images", json=entry)
    return response


def _model(client: TestClient, start: dict[str, str] | None = None) -> httpx.Response:
    for name in ("alpha-key", "beta-key"):
        client.post("/api/v1/secrets", json={"name": name, "value": f"value-{name}"})
    document: dict[str, Any] = {"providers": [OPENAI, ANTHROPIC]} | BUDGET
    if start is not None:
        document["start"] = start
    response: httpx.Response = client.post(
        "/api/v1/policies", json={"kind": "model", "document": document}
    )
    return response


def _run(
    client: TestClient, spec_body: dict[str, Any], harness: str, start: dict[str, str]
) -> httpx.Response:
    _register(client, manifest=MANIFEST)
    spec_body["image"] = {"id": "image_beta", "digest": DIGEST}
    spec_body["model"] = {"policy": _model(client, start).json()["id"]}
    spec_body["harness"] = harness
    response: httpx.Response = client.post("/api/v1/runs", json=spec_body, headers=KEY)
    return response


def test_the_manifest_states_the_agents_of_the_image(client: TestClient) -> None:
    created = _register(client, manifest=MANIFEST)

    assert created.status_code == 201, created.text
    agents = created.json()["agents"]
    assert [agent["name"] for agent in agents] == ["claude", "codex", "goose"]
    assert agents[0] == {
        "name": "claude",
        "title": "Claude Code",
        "apis": ["anthropic"],
        "subscription": True,
    }
    assert agents[2]["apis"] == ["anthropic", "gemini", "openai"]
    assert client.get("/api/v1/images/image_beta").json()["agents"] == agents
    assert client.get("/api/v1/images").json()[0]["agents"] == agents


def test_without_a_manifest_the_agents_are_not_stated(client: TestClient) -> None:
    created = _register(client).json()

    assert (created["agents"], created["console"]) == (None, "ttyS0")


@pytest.mark.parametrize(("stated", "console"), [({}, "ttyS0"), ({"console": "hvc0"}, "hvc0")])
def test_the_manifest_states_the_console_of_the_image(
    client: TestClient, stated: dict[str, str], console: str
) -> None:
    created = _register(client, manifest=MANIFEST | stated)

    assert created.json()["console"] == console
    assert client.get("/api/v1/images").json()[0]["console"] == console
    assert _register(client, manifest=MANIFEST | {"console": console}).status_code == 200
    other = "ttyS0" if console == "hvc0" else "hvc0"
    assert _register(client, manifest=MANIFEST | {"console": other}).status_code == 409


@pytest.mark.parametrize(("stated", "checkpoint"), [({}, False), ({"checkpoint": True}, True)])
def test_the_manifest_states_whether_the_image_can_checkpoint(
    client: TestClient, stated: dict[str, bool], checkpoint: bool
) -> None:
    created = _register(client, manifest=MANIFEST | stated)

    assert created.json()["checkpoint"] is checkpoint
    assert client.get("/api/v1/images").json()[0]["checkpoint"] is checkpoint
    assert _register(client, manifest=MANIFEST | {"checkpoint": checkpoint}).status_code == 200
    assert _register(client, manifest=MANIFEST | {"checkpoint": not checkpoint}).status_code == 409


def test_an_image_without_a_manifest_cannot_checkpoint(client: TestClient) -> None:
    assert _register(client).json()["checkpoint"] is False


def test_a_console_the_runner_cannot_wire_is_refused(client: TestClient) -> None:
    assert _register(client, manifest=MANIFEST | {"console": "ttyS2"}).status_code == 422


def test_the_runner_boots_the_console_the_image_states(
    client: TestClient, register: Callable[..., dict[str, str]], spec_body: dict[str, Any]
) -> None:
    _register(client, manifest=MANIFEST | {"console": "hvc0"})
    spec_body["image"] = {"id": "image_beta", "digest": DIGEST}
    client.post("/api/v1/runs", json=spec_body, headers=KEY)
    runner = register()
    bearer = {"Authorization": f"Bearer {runner['token']}"}
    path = f"/api/v1/runners/{runner['runner_id']}"
    client.post(f"{path}/heartbeat", json={"capacity": 1}, headers=bearer)

    [run] = client.get(f"{path}/runs", headers=bearer).json()["runs"]

    assert run["console"] == "hvc0"


@pytest.mark.parametrize(
    "manifest",
    [
        MANIFEST | {"sha256": "e" * 64},
        MANIFEST | {"agents": []},
        MANIFEST | {"agents": [*AGENTS, AGENTS[0]]},
        MANIFEST | {"agents": [{"name": "kiro", "title": "Kiro", "apis": ["openai"]}]},
        MANIFEST | {"agents": [{"name": "pi", "title": "Pi", "apis": []}]},
        MANIFEST | {"agents": [{"name": "pi", "title": "Pi", "apis": ["openai", "openai"]}]},
        MANIFEST | {"agents": [{"name": "pi", "title": "", "apis": ["openai"]}]},
        MANIFEST | {"version": "2.0.0"},
    ],
)
def test_a_bad_manifest_is_refused(client: TestClient, manifest: dict[str, Any]) -> None:
    assert _register(client, manifest=manifest).status_code == 422


def test_the_same_manifest_replays_and_another_is_a_conflict(client: TestClient) -> None:
    created = _register(client, manifest=MANIFEST).json()

    again = _register(client, manifest=MANIFEST)

    assert (again.status_code, again.json()) == (200, created)
    assert _register(client, manifest=MANIFEST | {"agents": AGENTS[:1]}).status_code == 409
    assert _register(client).status_code == 409


def test_a_delete_takes_the_agents_of_the_image(client: TestClient, db: Database) -> None:
    _register(client, manifest=MANIFEST | {"console": "hvc0", "checkpoint": True})

    assert client.delete("/api/v1/images/image_beta").status_code == 204

    with Session(db.engine) as session:
        assert session.exec(select(ImageHarness)).all() == []
        assert session.exec(select(ImageConsole)).all() == []
        assert session.exec(select(ImageCheckpoint)).all() == []
    assert _register(client, manifest=MANIFEST | {"agents": AGENTS[:1]}).status_code == 201


def test_every_table_naming_an_image_is_cleaned_up_and_none_has_a_foreign_key(
    db: Database,
) -> None:
    schema = inspect(db.engine)
    tables = SQLModel.metadata.tables

    naming = {name for name, table in tables.items() if "image_id" in table.columns}

    assert naming == {model.__tablename__ for model, _ in DEPENDENTS}
    assert all(schema.get_foreign_keys(name) == [] for name in schema.get_table_names())


def test_a_run_of_an_agent_the_image_lacks_is_refused(
    client: TestClient, spec_body: dict[str, Any]
) -> None:
    refused = _run(client, spec_body, "kimi", {})

    assert refused.status_code == 422
    assert refused.json()["detail"] == "image image_beta has no agent kimi"


def test_an_image_without_stated_agents_takes_any_agent(
    client: TestClient, spec_body: dict[str, Any]
) -> None:
    spec_body["harness"] = "kimi"

    assert client.post("/api/v1/runs", json=spec_body, headers=KEY).status_code == 201


def test_a_start_model_is_kept_only_when_set(client: TestClient) -> None:
    plain = _model(client).json()
    chosen = _model(client, {"goose": "alpha-mini", "claude": "beta-pro"}).json()

    assert "start" not in plain["document"]
    assert chosen["document"]["start"] == {"claude": "beta-pro", "goose": "alpha-mini"}
    assert list(chosen["document"]["start"]) == ["claude", "goose"]


@pytest.mark.parametrize(
    "start", [{"goose": "gamma-max"}, {"kiro": "alpha-mini"}, {"goose": "../x"}]
)
def test_a_start_model_the_policy_does_not_serve_is_refused(
    client: TestClient, start: dict[str, str]
) -> None:
    assert _model(client, start).status_code == 422


@pytest.mark.parametrize(
    ("harness", "start", "status"),
    [
        ("codex", {"codex": "alpha-large"}, 201),
        ("goose", {"goose": "beta-pro"}, 201),
        ("goose", {"codex": "beta-pro"}, 201),
        ("codex", {"codex": "beta-pro"}, 422),
        ("claude", {"claude": "alpha-mini"}, 422),
    ],
)
def test_the_start_model_of_the_agent_speaks_one_of_its_apis(
    client: TestClient,
    spec_body: dict[str, Any],
    harness: str,
    start: dict[str, str],
    status: int,
) -> None:
    answer = _run(client, spec_body, harness, start)

    assert answer.status_code == status, answer.text
    if status == 422:
        assert answer.json()["detail"] == (
            f"agent {harness} of image image_beta speaks no api of provider beta"
            if harness == "codex"
            else f"agent {harness} of image image_beta speaks no api of provider alpha"
        )


def test_a_started_run_keeps_a_start_model_its_agent_speaks(
    client: TestClient, register: Callable[..., dict[str, str]], spec_body: dict[str, Any]
) -> None:
    run_id = _run(client, spec_body, "codex", {}).json()["id"]
    runner = register()
    bearer = {"Authorization": f"Bearer {runner['token']}"}
    path = f"/api/v1/runners/{runner['runner_id']}"
    client.post(f"{path}/heartbeat", json={"capacity": 1}, headers=bearer)
    client.get(f"{path}/runs", headers=bearer)
    for expected, target in (("PENDING", "STARTING"), ("STARTING", "STARTED")):
        client.post(
            f"{path}/runs/{run_id}/transition",
            json={"lease_id": runner["lease_id"], "expected": expected, "target": target},
            headers=bearer,
        )
    other = _model(client, {"codex": "beta-pro"}).json()["id"]

    refused = client.post(
        f"/api/v1/runs/{run_id}/policies", json={"kind": "model", "policy_id": other}
    )

    assert refused.status_code == 422
    assert "speaks no api of provider beta" in refused.json()["detail"]
