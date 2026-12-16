"""The browser policy: what it names, the browser a Run takes from it, what it holds."""

from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from naos_api.models import RunBrowser
from naos_api.spec import ProfileSpec

Register = Any
HEX = "6" * 64
DIGEST = f"sha256:{HEX}"
URL = "https://images.example.com/naos-sandbox-0.2.0.qcow2"
IMAGE = {"id": "naos-sandbox-0.2.0", "digest": DIGEST}
RUNTIME = {"cpu": 1, "memory_mib": 1024, "disk_gib": 2}
KEY = {"Idempotency-Key": "key-browser"}
LIMITS = {"call_timeout_seconds": 30, "snapshot_bytes": 262144, "screenshot_bytes": 524288}


def _bearer(runner: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {runner['token']}"}


@pytest.fixture
def image(client: TestClient) -> dict[str, str]:
    manifest = {"sha256": HEX, "console": "hvc0", "tags": ["sandbox"]}
    entry = {**IMAGE, "version": "0.2.0", "url": URL, "manifest": manifest}
    assert client.post("/api/v1/images", json=entry).status_code == 201
    return IMAGE


@pytest.fixture
def network(client: TestClient) -> str:
    document = {"allow": [{"protocol": "https", "host": "example.com"}]}
    created = client.post("/api/v1/policies", json={"kind": "network", "document": document})
    assert created.status_code == 201, created.text
    policy_id: str = created.json()["id"]
    return policy_id


def _browser(client: TestClient, image: dict[str, str], **document: Any) -> httpx.Response:
    body = {"kind": "browser", "document": {"image": image, "runtime": RUNTIME} | document}
    response: httpx.Response = client.post("/api/v1/policies", json=body)
    return response


def _run(client: TestClient, spec_body: dict[str, Any], policy: str) -> httpx.Response:
    response: httpx.Response = client.post(
        "/api/v1/runs", json={**spec_body, "browser": {"policy": policy}}, headers=KEY
    )
    return response


@pytest.fixture
def started(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    image: dict[str, str],
    network: str,
) -> tuple[dict[str, str], str, str]:
    policy = _browser(client, image, network={"policy": network}).json()["id"]
    created = _run(client, spec_body, policy)
    assert created.status_code == 201, created.text
    runner = register()
    client.post(
        f"/api/v1/runners/{runner['runner_id']}/heartbeat",
        json={"capacity": 1},
        headers=_bearer(runner),
    )
    return runner, created.json()["id"], policy


def test_a_spec_without_a_browser_policy_keeps_its_digest(spec_body: dict[str, Any]) -> None:
    plain = ProfileSpec.model_validate({k: v for k, v in spec_body.items() if k != "image"})
    chosen = {**plain.model_dump(mode="json"), "browser": {"policy": "browserpol_" + "a" * 32}}

    assert "browser" not in plain.model_dump(mode="json")
    assert (
        ProfileSpec.model_validate(chosen).model_dump(mode="json")["browser"] == chosen["browser"]
    )


def test_a_browser_policy_stores_its_limits_and_replays(
    client: TestClient, image: dict[str, str], network: str
) -> None:
    created = _browser(client, image, network={"policy": network})

    assert created.status_code == 201, created.text
    body = created.json()
    assert body["id"].startswith("browserpol_")
    assert body["document"] == {
        "image": IMAGE,
        "runtime": RUNTIME,
        "network": {"policy": network},
        "limits": LIMITS,
    }
    assert _browser(client, image, network={"policy": network}).status_code == 200


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"image": {"id": "image_alpha", "digest": "sha256:" + "0" * 64}}, "image_not_registered"),
        ({"network": {"policy": "netpol_" + "0" * 32}}, "policy_not_found"),
    ],
)
def test_a_bad_browser_policy_is_refused(
    client: TestClient, image: dict[str, str], change: dict[str, Any], code: str
) -> None:
    refused = _browser(client, change.pop("image", image), **change)

    assert (refused.status_code, refused.json()["error"]) == (422, code)


def test_a_limit_out_of_bounds_is_refused(client: TestClient, image: dict[str, str]) -> None:
    refused = _browser(client, image, limits={"snapshot_bytes": 1 << 30})

    assert refused.status_code == 422


def test_an_agent_image_is_no_browser(client: TestClient, spec_body: dict[str, Any]) -> None:
    refused = _browser(client, spec_body["image"])

    assert refused.json()["error"] == "browser_image_not_sandbox"


def test_a_network_policy_of_another_kind_is_refused(
    client: TestClient, image: dict[str, str], spec_body: dict[str, Any]
) -> None:
    refused = _browser(client, image, network=spec_body["model"])

    assert refused.json()["error"] == "policy_not_found"


def test_a_run_takes_its_browser_and_its_runner_gets_it(
    client: TestClient, started: tuple[dict[str, str], str, str], network: str
) -> None:
    runner, run_id, policy = started

    state = client.get(f"/api/v1/runners/{runner['runner_id']}/runs", headers=_bearer(runner))

    assert state.status_code == 200, state.text
    run = state.json()["runs"][0]
    assert run["spec"]["browser"] == {"policy": policy}
    browser = run["browser"]
    assert browser["policy_id"] == policy
    assert browser["image"] | {"console": None} == IMAGE | {"url": URL, "console": None}
    assert browser["runtime"] == RUNTIME
    assert browser["network"] == client.get(f"/api/v1/policies/{network}").json()["document"]
    assert browser["limits"] == LIMITS
    assert "browser" not in run["policies"]
    assert client.get(f"/api/v1/runs/{run_id}").json()["spec"]["browser"] == {"policy": policy}


def test_a_run_without_a_browser_policy_gets_none(
    client: TestClient, register: Register, spec_body: dict[str, Any]
) -> None:
    created = client.post("/api/v1/runs", json=spec_body, headers=KEY)
    runner = register()
    client.post(
        f"/api/v1/runners/{runner['runner_id']}/heartbeat",
        json={"capacity": 1},
        headers=_bearer(runner),
    )

    state = client.get(f"/api/v1/runners/{runner['runner_id']}/runs", headers=_bearer(runner))

    assert "browser" not in created.json()["spec"]
    assert state.json()["runs"][0]["browser"] is None


def test_a_run_needs_the_image_its_browser_policy_names(
    client: TestClient, image: dict[str, str], spec_body: dict[str, Any], session: Session
) -> None:
    policy = _browser(client, image).json()["id"]
    client.delete(f"/api/v1/images/{IMAGE['id']}")

    refused = _run(client, spec_body, policy)

    assert refused.json()["error"] == "image_not_registered"
    assert session.exec(select(RunBrowser)).all() == []


def test_a_browser_policy_held_by_a_run_stays_until_it_ends(
    client: TestClient, started: tuple[dict[str, str], str, str]
) -> None:
    _, run_id, policy = started

    viewed = client.get(f"/api/v1/policies/{policy}").json()
    refused = client.delete(f"/api/v1/policies/{policy}")

    assert (viewed["runs_open"], viewed["runs_total"]) == (1, 1)
    assert refused.status_code == 409
    assert [run["id"] for run in client.get(f"/api/v1/runs?policy={policy}").json()] == [run_id]


def test_a_network_policy_a_browser_policy_names_is_not_deleted(
    client: TestClient, image: dict[str, str], network: str
) -> None:
    named = _browser(client, image, network={"policy": network}).json()["id"]

    refused = client.delete(f"/api/v1/policies/{network}")

    assert (refused.status_code, refused.json()["error"]) == (409, "policy_busy")
    assert client.delete(f"/api/v1/policies/{named}").status_code == 204
    assert client.delete(f"/api/v1/policies/{network}").status_code == 204


def test_an_image_a_run_s_browser_boots_is_not_deleted(
    client: TestClient, started: tuple[dict[str, str], str, str]
) -> None:
    refused = client.delete(f"/api/v1/images/{IMAGE['id']}")

    assert refused.status_code == 409


def test_the_browser_policy_of_a_run_never_changes(
    client: TestClient, started: tuple[dict[str, str], str, str]
) -> None:
    _, run_id, policy = started

    refused = client.post(
        f"/api/v1/runs/{run_id}/policies", json={"kind": "browser", "policy_id": policy}
    )

    assert refused.json()["error"] == "browser_policy_fixed"


def test_a_deleted_run_takes_its_browser_along(
    client: TestClient, started: tuple[dict[str, str], str, str], session: Session
) -> None:
    _, run_id, _ = started
    client.post(f"/api/v1/runs/{run_id}/stop")
    session.expire_all()

    assert client.delete(f"/api/v1/runs/{run_id}").status_code == 204

    assert session.exec(select(RunBrowser)).all() == []
