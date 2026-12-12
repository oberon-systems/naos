from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlmodel import Session, select

from naos_api import runners
from naos_api.clock import now_ts
from naos_api.lifecycle import RunStatus
from naos_api.models import AuditEvent, ImageCheckpoint, RunSuspension

S = RunStatus
Register = Callable[..., dict[str, str]]


@pytest.fixture(autouse=True)
def _freezing_image(session: Session) -> None:
    session.add(ImageCheckpoint(image_id="image_alpha"))
    session.commit()


def _bearer(runner: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {runner['token']}"}


def _move(client: TestClient, runner: dict[str, str], run_id: str, expected: S, target: S) -> None:
    body: dict[str, Any] = {"lease_id": runner["lease_id"], "expected": expected, "target": target}
    if target is S.FAILED:
        body["reason"] = "alpha"
    moved = client.post(
        f"/api/v1/runners/{runner['runner_id']}/runs/{run_id}/transition",
        json=body,
        headers=_bearer(runner),
    )
    assert moved.status_code == 200, moved.text


def _desired(client: TestClient, runner: dict[str, str], run_id: str) -> dict[str, Any]:
    response = client.get(f"/api/v1/runners/{runner['runner_id']}/runs", headers=_bearer(runner))
    assert response.status_code == 200, response.text
    found: dict[str, Any] = next(run for run in response.json()["runs"] if run["id"] == run_id)
    return found


@pytest.fixture
def started(
    client: TestClient, register: Register, spec_body: dict[str, Any], mount_body: dict[str, Any]
) -> tuple[dict[str, str], str]:
    document = {**mount_body, "workspace": {**mount_body["workspace"], "mode": "rw"}}
    mount = client.post("/api/v1/policies", json={"kind": "mount", "document": document})
    assert mount.status_code == 201, mount.text
    body = {**spec_body, "mounts": {"policy": mount.json()["id"]}, "merge": {"policy": "ask"}}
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
    _move(client, runner, run_id, S.PENDING, S.STARTING)
    _move(client, runner, run_id, S.STARTING, S.STARTED)
    return runner, run_id


def _suspend(client: TestClient, run_id: str) -> Response:
    response: Response = client.post(f"/api/v1/runs/{run_id}/suspend")
    return response


def _events(session: Session, name: str) -> list[AuditEvent]:
    return list(session.exec(select(AuditEvent).where(AuditEvent.event == name)).all())


def test_a_suspended_run_stays_started_and_the_runner_is_told_to_pause_it(
    client: TestClient, started: tuple[dict[str, str], str], session: Session
) -> None:
    runner, run_id = started

    suspended = _suspend(client, run_id)
    again = _suspend(client, run_id)

    assert suspended.status_code == again.status_code == 200, suspended.text
    read = suspended.json()
    assert read["status"] == "STARTED"
    assert read["suspended_by"] == "alpha" and read["suspended_at"] is not None
    assert again.json()["suspended_at"] == read["suspended_at"]
    assert _desired(client, runner, run_id)["suspended"] is True
    listed = client.get("/api/v1/runs").json()
    assert [row["suspended_by"] for row in listed] == ["alpha"]
    assert len(_events(session, "run_suspended")) == 1


def test_a_resumed_run_runs_again_and_a_second_resume_changes_nothing(
    client: TestClient, started: tuple[dict[str, str], str], session: Session
) -> None:
    runner, run_id = started
    _suspend(client, run_id)

    resumed = client.post(f"/api/v1/runs/{run_id}/resume")
    again = client.post(f"/api/v1/runs/{run_id}/resume")

    assert resumed.status_code == again.status_code == 200, resumed.text
    assert resumed.json()["suspended_at"] is None
    assert _desired(client, runner, run_id)["suspended"] is False
    assert len(_events(session, "run_resumed")) == 1


def test_only_a_started_run_is_suspended_or_resumed(
    client: TestClient, spec_body: dict[str, Any]
) -> None:
    created = client.post("/api/v1/runs", json=spec_body, headers={"Idempotency-Key": "key-1"})
    run_id = created.json()["id"]

    for action in ("suspend", "resume"):
        refused = client.post(f"/api/v1/runs/{run_id}/{action}")
        assert refused.status_code == 409
        assert refused.json()["error"] == "suspend_run_not_started"
    assert client.post("/api/v1/runs/run_missing/suspend").status_code == 404


def test_a_checkpoint_and_a_suspension_exclude_each_other(
    client: TestClient, started: tuple[dict[str, str], str]
) -> None:
    _, run_id = started
    assert client.post(f"/api/v1/runs/{run_id}/checkpoints").status_code == 201

    refused = _suspend(client, run_id)
    assert refused.status_code == 409 and refused.json()["error"] == "checkpoint_open"

    assert client.post(f"/api/v1/runs/{run_id}/checkpoints/1/reject").status_code == 200
    assert _suspend(client, run_id).status_code == 200
    blocked = client.post(f"/api/v1/runs/{run_id}/checkpoints")
    assert blocked.status_code == 409 and blocked.json()["error"] == "checkpoint_run_suspended"


def test_stopping_a_suspended_run_ends_the_suspension(
    client: TestClient, started: tuple[dict[str, str], str], session: Session
) -> None:
    runner, run_id = started
    _suspend(client, run_id)

    stopped = client.post(f"/api/v1/runs/{run_id}/stop")

    assert stopped.json()["status"] == "STOPPING" and stopped.json()["suspended_at"] is None
    assert session.exec(select(RunSuspension)).all() == []
    assert _desired(client, runner, run_id)["suspended"] is False


def test_a_lapsed_lease_fails_a_suspended_run_and_ends_the_suspension(
    client: TestClient, started: tuple[dict[str, str], str], session: Session
) -> None:
    _, run_id = started
    _suspend(client, run_id)

    runners.expire_leases(session, now_ts() + 86_400)

    assert client.get(f"/api/v1/runs/{run_id}").json()["status"] == "FAILED"
    assert session.exec(select(RunSuspension)).all() == []


def test_deleting_a_run_takes_its_suspension(
    client: TestClient, started: tuple[dict[str, str], str], session: Session
) -> None:
    runner, run_id = started
    _move(client, runner, run_id, S.STARTED, S.FAILED)
    session.add(RunSuspension(run_id=run_id, suspended_by="alpha"))
    session.commit()

    assert client.delete(f"/api/v1/runs/{run_id}").status_code == 204
    assert session.exec(select(RunSuspension)).all() == []
