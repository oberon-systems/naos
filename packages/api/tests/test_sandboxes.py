"""Sandboxes: their profiles and recipes, the a2a policy naming them, the sandbox a Run takes."""

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, col, select

from naos_api.lifecycle import RunStatus
from naos_api.models import AuditEvent, RunSandbox
from naos_api.sandboxes import branch_key
from naos_api.spec import ProfileSpec

S = RunStatus
Register = Callable[..., dict[str, str]]
HEX = "5" * 64
DIGEST = f"sha256:{HEX}"
URL = "https://images.example.com/naos-sandbox-0.1.0.qcow2"
IMAGE = {"id": "naos-sandbox-0.1.0", "digest": DIGEST}
RECIPE = "#!/bin/sh\ndocker build -t alpha /srv/alpha\n"
RUNTIME = {"cpu": 2, "memory_mib": 2048, "disk_gib": 8}
KEY = {"Idempotency-Key": "key-sandbox"}


def _bearer(runner: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {runner['token']}"}


@pytest.fixture
def image(client: TestClient) -> dict[str, str]:
    manifest = {"sha256": HEX, "console": "hvc0", "tags": ["sandbox"]}
    entry = {**IMAGE, "version": "0.1.0", "url": URL, "manifest": manifest}
    assert client.post("/api/v1/images", json=entry).status_code == 201
    return IMAGE


def _network(client: TestClient, host: str) -> str:
    document = {"allow": [{"protocol": "https", "host": host}]}
    created = client.post("/api/v1/policies", json={"kind": "network", "document": document})
    assert created.status_code == 201, created.text
    policy_id: str = created.json()["id"]
    return policy_id


def _spec(image: dict[str, str], **changes: Any) -> dict[str, Any]:
    return {"image": image, "recipe": RECIPE, "runtime": RUNTIME} | changes


def _profile(client: TestClient, name: str = "alpha", **spec: Any) -> httpx.Response:
    response: httpx.Response = client.post(
        "/api/v1/sandbox-profiles", json={"name": name, "spec": spec}
    )
    return response


def _a2a(client: TestClient, sandbox: str = "alpha", **peer: Any) -> httpx.Response:
    document = {"peers": [{"sandbox": sandbox} | peer]}
    response: httpx.Response = client.post(
        "/api/v1/policies", json={"kind": "a2a", "document": document}
    )
    return response


def _events(session: Session, event: str) -> list[dict[str, Any]]:
    rows = session.exec(select(AuditEvent).where(col(AuditEvent.event) == event)).all()
    return [row.data for row in rows]


@pytest.fixture
def started(
    client: TestClient, register: Register, spec_body: dict[str, Any], image: dict[str, str]
) -> tuple[dict[str, str], str, str]:
    assert _profile(client, **_spec(image)).status_code == 201
    policy = _a2a(client).json()["id"]
    created = client.post(
        "/api/v1/runs", json={**spec_body, "a2a": {"policy": policy}}, headers=KEY
    )
    assert created.status_code == 201, created.text
    runner = register()
    beat = client.post(
        f"/api/v1/runners/{runner['runner_id']}/heartbeat",
        json={"capacity": 1},
        headers=_bearer(runner),
    )
    runner["lease_id"] = beat.json()["lease"]["id"]
    return runner, created.json()["id"], policy


def _state(client: TestClient, runner: dict[str, str]) -> dict[str, Any]:
    response = client.get(f"/api/v1/runners/{runner['runner_id']}/runs", headers=_bearer(runner))
    assert response.status_code == 200, response.text
    state: dict[str, Any] = response.json()
    return state


def _report(client: TestClient, runner: dict[str, str], key: str, **body: Any) -> httpx.Response:
    entry = {
        "profile_name": "alpha",
        "image_id": IMAGE["id"],
        "image_digest": DIGEST,
        "status": "ready",
    } | body
    response: httpx.Response = client.put(
        f"/api/v1/runners/{runner['runner_id']}/branches/{key}", json=entry, headers=_bearer(runner)
    )
    return response


def test_a_spec_without_an_a2a_policy_keeps_its_digest(spec_body: dict[str, Any]) -> None:
    plain = ProfileSpec.model_validate({k: v for k, v in spec_body.items() if k != "image"})
    chosen = {**plain.model_dump(mode="json"), "a2a": {"policy": "a2apol_" + "a" * 32}}

    assert "a2a" not in plain.model_dump(mode="json")
    assert ProfileSpec.model_validate(chosen).model_dump(mode="json")["a2a"] == chosen["a2a"]


def test_a_profile_stores_its_recipe_and_replays(client: TestClient, image: dict[str, str]) -> None:
    created = _profile(client, **_spec(image))

    assert created.status_code == 201, created.text
    body = created.json()
    assert body["id"].startswith("sbxprof_")
    assert body["recipe"] == RECIPE
    assert body["spec"]["recipe"].startswith("sha256:")
    assert body["spec"]["limits"] == {
        "job_timeout_seconds": 3600,
        "max_jobs": 4,
        "output_bytes": 262144,
    }
    recipe = client.get(f"/api/v1/sandbox-recipes/{body['spec']['recipe']}")
    assert recipe.json()["script"] == RECIPE
    assert _profile(client, **_spec(image)).status_code == 200
    conflict = _profile(client, **_spec(image, recipe="true\n"))
    assert (conflict.status_code, conflict.json()["error"]) == (409, "sandbox_profile_conflict")


def test_a_profile_without_a_recipe_boots_the_image_as_it_is(
    client: TestClient, image: dict[str, str]
) -> None:
    body = _profile(client, **_spec(image, recipe="  \n")).json()

    assert (body["spec"]["recipe"], body["recipe"]) == (None, None)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"image": {"id": "image_alpha", "digest": "sha256:" + "0" * 64}}, "image_not_registered"),
        ({"recipe": "é" * 40000}, "sandbox_recipe_too_large"),
        ({"network": {"build": {"policy": "netpol_" + "0" * 32}}}, "policy_not_found"),
    ],
)
def test_a_bad_profile_is_refused(
    client: TestClient, image: dict[str, str], change: dict[str, Any], code: str
) -> None:
    refused = _profile(client, **(_spec(image) | change))

    assert (refused.status_code, refused.json()["error"]) == (422, code)


def test_an_agent_image_is_no_sandbox_base(
    client: TestClient, spec_body: dict[str, Any], image: dict[str, str]
) -> None:
    refused = _profile(client, **_spec(spec_body["image"]))

    assert refused.json()["error"] == "sandbox_image_not_sandbox"


def test_a_network_policy_of_another_kind_is_refused(
    client: TestClient, image: dict[str, str], spec_body: dict[str, Any]
) -> None:
    model = spec_body["model"]["policy"]

    refused = _profile(client, **_spec(image, network={"run": {"policy": model}}))

    assert refused.json()["error"] == "policy_not_found"


def test_an_a2a_policy_names_an_existing_profile_and_sorts_its_skills(
    client: TestClient, image: dict[str, str]
) -> None:
    assert _a2a(client).json()["error"] == "sandbox_profile_not_found"
    _profile(client, **_spec(image))

    created = _a2a(client, skills=["reset", "exec"])

    assert created.status_code == 201, created.text
    assert created.json()["id"].startswith("a2apol_")
    assert created.json()["document"] == {
        "peers": [{"name": "sandbox", "sandbox": "alpha", "skills": ["exec", "reset"]}],
        "max_tasks": 4,
    }
    assert _a2a(client, skills=["exec", "reset"]).status_code == 200


@pytest.mark.parametrize(
    ("peer", "status", "code"),
    [
        ({"skills": []}, 422, "a2a_peer_no_skill"),
        ({"skills": ["exec", "exec"]}, 422, "a2a_skill_repeated"),
        ({"skills": ["teleport"]}, 422, None),
        ({"name": "Sandbox"}, 422, None),
    ],
)
def test_a_bad_a2a_policy_is_refused(
    client: TestClient, image: dict[str, str], peer: dict[str, Any], status: int, code: str | None
) -> None:
    _profile(client, **_spec(image))

    refused = _a2a(client, **peer)

    assert refused.status_code == status
    assert refused.json().get("error") == code


def test_an_a2a_policy_names_at_most_one_sandbox(client: TestClient, image: dict[str, str]) -> None:
    _profile(client, **_spec(image))
    peers = [{"sandbox": "alpha"}, {"name": "beta", "sandbox": "alpha"}]

    refused = client.post("/api/v1/policies", json={"kind": "a2a", "document": {"peers": peers}})

    assert refused.status_code == 422
    assert refused.json()["error"] == "a2a_sandbox_repeated"


def test_a_profile_named_by_an_a2a_policy_is_not_deleted(
    client: TestClient, image: dict[str, str], session: Session
) -> None:
    profile = _profile(client, **_spec(image)).json()
    policy = _a2a(client).json()["id"]

    assert client.get(f"/api/v1/sandbox-profiles/{profile['id']}").json()["policies"] == [policy]
    refused = client.delete(f"/api/v1/sandbox-profiles/{profile['id']}")
    assert (refused.status_code, refused.json()["error"]) == (409, "sandbox_profile_named")
    assert client.delete(f"/api/v1/policies/{policy}").status_code == 204
    assert client.delete(f"/api/v1/sandbox-profiles/{profile['id']}").status_code == 204
    assert _events(session, "sandbox_profile_deleted") == [
        {"profile_id": profile["id"], "name": "alpha"}
    ]


def test_a_network_policy_of_a_profile_is_not_deleted(
    client: TestClient, image: dict[str, str]
) -> None:
    network = _network(client, "alpha.example.com")
    _profile(client, **_spec(image, network={"build": {"policy": network}}))

    refused = client.delete(f"/api/v1/policies/{network}")

    assert (refused.status_code, refused.json()["error"]) == (409, "policy_busy")


def test_a_profile_changes_and_is_audited_once(
    client: TestClient, image: dict[str, str], session: Session
) -> None:
    profile = _profile(client, **_spec(image)).json()
    url = f"/api/v1/sandbox-profiles/{profile['id']}"

    changed = client.put(url, json={"spec": _spec(image, recipe="true\n")})
    again = client.put(url, json={"spec": _spec(image, recipe="true\n")})

    assert changed.status_code == 200, changed.text
    assert changed.json()["recipe"] == "true\n"
    assert again.json()["digest"] == changed.json()["digest"]
    assert len(_events(session, "sandbox_profile_updated")) == 1
    assert [row["name"] for row in client.get("/api/v1/sandbox-profiles").json()] == ["alpha"]


def test_a_run_takes_the_sandbox_as_it_stood(
    client: TestClient,
    image: dict[str, str],
    started: tuple[dict[str, str], str, str],
) -> None:
    runner, run_id, policy = started
    profile = client.get("/api/v1/sandbox-profiles").json()[0]
    client.put(
        f"/api/v1/sandbox-profiles/{profile['id']}", json={"spec": _spec(image, recipe="true\n")}
    )

    state = _state(client, runner)
    run = next(item for item in state["runs"] if item["id"] == run_id)

    assert run["spec"]["a2a"] == {"policy": policy}
    assert run["policies"]["a2a"]["peers"][0]["sandbox"] == "alpha"
    sandbox = run["sandbox"]
    assert sandbox["recipe"]["script"] == RECIPE
    assert sandbox["image"] == {**IMAGE, "url": URL, "console": "hvc0"}
    assert sandbox["network"] == {"build": None, "run": None}
    assert sandbox["runtime"] == RUNTIME
    assert sandbox["branch_key"] == branch_key(DIGEST, profile["spec"]["recipe"], None, 8)
    assert state["branches"] == [sandbox["branch_key"]]


def test_a_run_without_an_a2a_policy_has_no_sandbox(
    client: TestClient, register: Register, spec_body: dict[str, Any]
) -> None:
    created = client.post("/api/v1/runs", json=spec_body, headers=KEY)
    runner = register()
    client.post(
        f"/api/v1/runners/{runner['runner_id']}/heartbeat",
        json={"capacity": 1},
        headers=_bearer(runner),
    )

    state = _state(client, runner)

    assert "a2a" not in created.json()["spec"]
    assert state["runs"][0]["sandbox"] is None
    assert state["runs"][0]["policies"]["a2a"] is None
    assert state["branches"] == []


def test_a_run_needs_the_image_its_sandbox_profile_names(
    client: TestClient, image: dict[str, str], spec_body: dict[str, Any], session: Session
) -> None:
    profile = _profile(client, **_spec(image)).json()
    policy = _a2a(client).json()["id"]
    client.delete(f"/api/v1/images/{IMAGE['id']}")

    refused = client.post(
        "/api/v1/runs", json={**spec_body, "a2a": {"policy": policy}}, headers=KEY
    )

    assert refused.json()["error"] == "image_not_registered"
    assert profile["name"] == "alpha"
    assert session.exec(select(RunSandbox)).all() == []


def test_an_a2a_policy_held_by_a_run_stays_until_it_ends(
    client: TestClient, started: tuple[dict[str, str], str, str]
) -> None:
    _, run_id, policy = started

    viewed = client.get(f"/api/v1/policies/{policy}").json()
    refused = client.delete(f"/api/v1/policies/{policy}")

    assert (viewed["runs_open"], viewed["runs_total"]) == (1, 1)
    assert refused.status_code == 409
    assert [run["id"] for run in client.get(f"/api/v1/runs?policy={policy}").json()] == [run_id]


def test_an_image_a_run_s_sandbox_boots_is_not_deleted(
    client: TestClient, started: tuple[dict[str, str], str, str]
) -> None:
    refused = client.delete(f"/api/v1/images/{IMAGE['id']}")

    assert refused.status_code == 409


def test_a_deleted_run_takes_its_sandbox_along(
    client: TestClient, started: tuple[dict[str, str], str, str], session: Session
) -> None:
    _, run_id, _ = started
    client.post(f"/api/v1/runs/{run_id}/stop")
    session.expire_all()

    assert client.delete(f"/api/v1/runs/{run_id}").status_code == 204

    assert session.exec(select(RunSandbox)).all() == []


def test_a_runner_reports_its_branches_and_an_operator_deletes_one(
    client: TestClient, register: Register, image: dict[str, str], session: Session
) -> None:
    runner = register()
    client.post(
        f"/api/v1/runners/{runner['runner_id']}/heartbeat",
        json={"capacity": 1},
        headers=_bearer(runner),
    )
    key = "a" * 64

    assert _report(client, runner, key, status="building").status_code == 204
    done = _report(client, runner, key, size_bytes=5 << 30, exit_code=0, log_tail="x" * 8192)
    assert done.status_code == 204, done.text
    assert _report(client, runner, key, size_bytes=5 << 30, used_at=100).status_code == 204

    listed = client.get(f"/api/v1/sandbox-branches?runner={runner['runner_id']}").json()
    assert [(row["key"], row["status"], row["size_bytes"]) for row in listed] == [
        (key, "ready", 5 << 30)
    ]
    assert [row["status"] for row in _events(session, "sandbox_branch_reported")] == [
        "building",
        "ready",
    ]
    assert _state(client, runner)["branches"] == [key]

    assert client.delete(f"/api/v1/sandbox-branches/{runner['runner_id']}/{key}").status_code == 204
    assert client.get("/api/v1/sandbox-branches").json() == []
    assert _state(client, runner)["branches"] == []
    gone = client.delete(f"/api/v1/sandbox-branches/{runner['runner_id']}/{key}")
    assert (gone.status_code, gone.json()["error"]) == (404, "sandbox_branch_not_found")


@pytest.mark.parametrize(
    "body",
    [
        {"log_tail": "x" * 8193},
        {"status": "lost"},
        {"exit_code": 256},
        {"image_digest": "sha256:short"},
    ],
)
def test_a_bad_branch_report_is_refused(
    client: TestClient, register: Register, body: dict[str, Any]
) -> None:
    runner = register()

    assert _report(client, runner, "b" * 64, **body).status_code == 422


def test_branches_of_a_deleted_image_are_dropped(
    client: TestClient, register: Register, image: dict[str, str]
) -> None:
    runner = register()
    _report(client, runner, "c" * 64)

    assert client.delete(f"/api/v1/images/{IMAGE['id']}").status_code == 204

    assert client.get("/api/v1/sandbox-branches").json() == []


def test_the_branch_key_follows_what_the_recipe_could_reach_not_the_cpu() -> None:
    allow = {"allow": [{"protocol": "https", "host": "alpha.example.com", "ip": None}], "deny": []}

    assert branch_key(DIGEST, None, None, 8) == branch_key(DIGEST, None, None, 8)
    assert branch_key(DIGEST, None, None, 8) != branch_key(DIGEST, None, allow, 8)
    assert branch_key(DIGEST, None, None, 8) != branch_key(DIGEST, None, None, 16)
    assert branch_key(DIGEST, None, None, 8) != branch_key(DIGEST, DIGEST, None, 8)
