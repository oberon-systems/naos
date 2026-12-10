import json
from collections.abc import Callable
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from sqlmodel import Session, SQLModel, select

from naos_api import runs
from naos_api.auth import require_operator_connection
from naos_api.features import EVERY
from naos_api.lifecycle import RunStatus
from naos_api.models import AuditEvent, ImageCheckpoint, RunCheckpoint
from naos_api.users import Principal

S = RunStatus
Register = Callable[..., dict[str, str]]
OPERATOR = Principal(user_id="usr_" + "a" * 32, name="alpha", features=EVERY, must_change=False)


def _file(path: str, sha: str, change: str = "created", **extra: Any) -> dict[str, Any]:
    return {
        "path": path,
        "change": change,
        "kind": "file",
        "size": 1,
        "sha256": sha * 64,
        "mode": 0o644,
        **extra,
    }


NOTES = _file("notes.txt", "a", "modified", base_sha256="f" * 64, base_mode=0o644)
FRESH = _file("fresh.txt", "b")


@pytest.fixture(autouse=True)
def _freezing_image(session: Session) -> None:
    session.add(ImageCheckpoint(image_id="image_alpha"))
    session.commit()


def _bearer(runner: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {runner['token']}"}


def _runner_post(
    client: TestClient, runner: dict[str, str], run_id: str, action: str, body: dict[str, Any]
) -> Response:
    response: Response = client.post(
        f"/api/v1/runners/{runner['runner_id']}/runs/{run_id}/{action}",
        json={"lease_id": runner["lease_id"], **body},
        headers=_bearer(runner),
    )
    return response


def _desired(client: TestClient, runner: dict[str, str]) -> dict[str, Any]:
    response = client.get(f"/api/v1/runners/{runner['runner_id']}/runs", headers=_bearer(runner))
    assert response.status_code == 200, response.text
    return {run["id"]: run for run in response.json()["runs"]}


def _started(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    mount_body: dict[str, Any],
    policy: str = "ask",
    mode: str = "rw",
) -> tuple[dict[str, str], str]:
    document = {**mount_body, "workspace": {**mount_body["workspace"], "mode": mode}}
    mount = client.post("/api/v1/policies", json={"kind": "mount", "document": document})
    assert mount.status_code == 201, mount.text
    body = {**spec_body, "mounts": {"policy": mount.json()["id"]}, "merge": {"policy": policy}}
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
        moved = _runner_post(
            client, runner, run_id, "transition", {"expected": expected, "target": target}
        )
        assert moved.status_code == 200, moved.text
    return runner, run_id


def _move(client: TestClient, runner: dict[str, str], run_id: str, expected: S, target: S) -> None:
    moved = _runner_post(
        client, runner, run_id, "transition", {"expected": expected, "target": target}
    )
    assert moved.status_code == 200, moved.text


def _request(client: TestClient, run_id: str) -> Response:
    response: Response = client.post(f"/api/v1/runs/{run_id}/checkpoints")
    return response


def _reported(
    client: TestClient, runner: dict[str, str], run_id: str, entries: list[dict[str, Any]]
) -> dict[str, Any]:
    requested = _request(client, run_id)
    assert requested.status_code == 201, requested.text
    seq = requested.json()["seq"]
    at = f"checkpoints/{seq}"
    assert _runner_post(client, runner, run_id, f"{at}/collecting", {}).status_code == 200
    reported = _runner_post(client, runner, run_id, f"{at}/diff", {"entries": entries})
    assert reported.status_code == 200, reported.text
    read: dict[str, Any] = client.get(f"/api/v1/runs/{run_id}/checkpoints/{seq}").json()
    return read


def _applied(
    client: TestClient, runner: dict[str, str], run_id: str, seq: int, applied: list[str]
) -> Response:
    return _runner_post(
        client,
        runner,
        run_id,
        f"checkpoints/{seq}/merge",
        {"outcome": "applied", "applied": applied},
    )


def _events(session: Session, name: str) -> list[dict[str, Any]]:
    rows = session.exec(select(AuditEvent).where(AuditEvent.event == name)).all()
    return [row.data for row in rows]


def test_a_checkpoint_merges_mid_run_and_the_run_keeps_going(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    mount_body: dict[str, Any],
    session: Session,
) -> None:
    runner, run_id = _started(client, register, spec_body, mount_body)

    requested = _request(client, run_id)
    told = _desired(client, runner)[run_id]["checkpoint"]
    collecting = _runner_post(client, runner, run_id, "checkpoints/1/collecting", {})
    reported = _runner_post(client, runner, run_id, "checkpoints/1/diff", {"entries": [NOTES]})
    decided = client.post(
        f"/api/v1/runs/{run_id}/checkpoints/1/merge", json={"paths": ["notes.txt"]}
    )
    carried = _desired(client, runner)[run_id]["checkpoint"]
    applied = _applied(client, runner, run_id, 1, ["notes.txt"])

    assert requested.status_code == 201
    assert requested.json()["status"] == "requested"
    assert told == {"seq": 1, "status": "requested", "decision": None}
    assert collecting.json()["status"] == "collecting"
    assert reported.json()["status"] == "waiting"
    assert reported.json()["changed"] == 1
    assert decided.json()["decision"] == {"paths": ["notes.txt"], "resolutions": {}}
    assert carried == {
        "seq": 1,
        "status": "waiting",
        "decision": {"paths": ["notes.txt"], "resolutions": {}},
    }
    assert applied.json()["status"] == "applied"
    assert _desired(client, runner)[run_id]["checkpoint"] is None
    assert client.get(f"/api/v1/runs/{run_id}").json()["status"] == S.STARTED
    assert _request(client, run_id).json()["seq"] == 2
    listed = client.get(f"/api/v1/runs/{run_id}/checkpoints").json()
    assert [(item["seq"], item["status"]) for item in listed] == [(1, "applied"), (2, "requested")]
    assert _events(session, "checkpoint_decided") == [{"seq": 1, "paths": 1, "resolutions": 0}]
    assert _events(session, "checkpoint_merged")[0]["outcome"] == "applied"


@pytest.mark.parametrize(
    ("policy", "mode", "status", "code"),
    [
        ("never", "rw", None, "checkpoint_merge_never"),
        ("ask", "ro", None, "checkpoint_workspace_read_only"),
        ("ask", "rw", S.STOPPING, "checkpoint_run_not_started"),
    ],
)
def test_a_checkpoint_is_refused_where_nothing_could_merge(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    mount_body: dict[str, Any],
    policy: str,
    mode: str,
    status: S | None,
    code: str,
) -> None:
    runner, run_id = _started(client, register, spec_body, mount_body, policy, mode)
    if status is not None:
        _move(client, runner, run_id, S.STARTED, status)

    refused = _request(client, run_id)

    assert refused.status_code == 409
    assert refused.json()["error"] == code


def test_a_checkpoint_is_refused_on_an_image_that_cannot_freeze_its_workspace(
    client: TestClient,
    session: Session,
    register: Register,
    spec_body: dict[str, Any],
    mount_body: dict[str, Any],
) -> None:
    _, run_id = _started(client, register, spec_body, mount_body)
    session.delete(session.get(ImageCheckpoint, "image_alpha"))
    session.commit()

    refused = _request(client, run_id)

    assert refused.status_code == 409
    assert refused.json()["error"] == "checkpoint_image_cannot_freeze"
    assert session.exec(select(RunCheckpoint)).all() == []


def test_one_checkpoint_is_open_at_a_time(
    client: TestClient, register: Register, spec_body: dict[str, Any], mount_body: dict[str, Any]
) -> None:
    _, run_id = _started(client, register, spec_body, mount_body)
    assert _request(client, run_id).status_code == 201

    refused = _request(client, run_id)

    assert refused.status_code == 409
    assert refused.json()["error"] == "checkpoint_open"


def test_an_entry_left_out_and_untouched_since_is_flagged_and_a_changed_one_is_not(
    client: TestClient, register: Register, spec_body: dict[str, Any], mount_body: dict[str, Any]
) -> None:
    runner, run_id = _started(client, register, spec_body, mount_body)
    other = _file("other.txt", "c")
    _reported(client, runner, run_id, [FRESH, NOTES, other])
    client.post(f"/api/v1/runs/{run_id}/checkpoints/1/merge", json={"paths": ["fresh.txt"]})
    assert _applied(client, runner, run_id, 1, ["fresh.txt"]).status_code == 200

    changed = _file("other.txt", "d")
    second = _reported(client, runner, run_id, [NOTES, changed])
    flags = {entry["path"]: entry.get("skipped_before", False) for entry in second["entries"]}
    client.post(f"/api/v1/runs/{run_id}/checkpoints/2/reject")
    _move(client, runner, run_id, S.STARTED, S.STOPPING)
    _move(client, runner, run_id, S.STOPPING, S.COLLECTING)
    final = _runner_post(client, runner, run_id, "diff", {"entries": [NOTES, changed]})
    merge = client.get(f"/api/v1/runs/{run_id}/merge").json()

    assert flags == {"notes.txt": True, "other.txt": False}
    assert final.status_code == 200
    assert {entry["path"]: entry.get("skipped_before", False) for entry in merge["entries"]} == {
        "notes.txt": True,
        "other.txt": True,
    }


def test_always_takes_everything_but_what_was_left_out_before(
    client: TestClient, register: Register, spec_body: dict[str, Any], mount_body: dict[str, Any]
) -> None:
    runner, run_id = _started(client, register, spec_body, mount_body, "always")
    makefile = _file("Makefile", "e", sensitive=True)

    first = _reported(client, runner, run_id, [NOTES])
    _applied(client, runner, run_id, 1, ["notes.txt"])
    second = _reported(client, runner, run_id, [FRESH, makefile])
    client.post(f"/api/v1/runs/{run_id}/checkpoints/2/merge", json={"paths": ["Makefile"]})
    _applied(client, runner, run_id, 2, ["Makefile"])
    third = _reported(client, runner, run_id, [FRESH])
    client.post(f"/api/v1/runs/{run_id}/checkpoints/3/reject")
    empty = _reported(client, runner, run_id, [])

    assert first["decision"] == {"paths": ["notes.txt"], "resolutions": {}}
    assert second["decision"] is None
    assert third["entries"][0]["skipped_before"] is True
    assert third["decision"] is None
    assert empty["status"] == "applied"
    assert empty["report"] == {"applied": [], "skipped": [], "exported": [], "backed_up": []}


def test_a_conflict_keeps_the_checkpoint_waiting_for_a_new_decision(
    client: TestClient, register: Register, spec_body: dict[str, Any], mount_body: dict[str, Any]
) -> None:
    runner, run_id = _started(client, register, spec_body, mount_body)
    _reported(client, runner, run_id, [NOTES])
    client.post(f"/api/v1/runs/{run_id}/checkpoints/1/merge", json={"paths": ["notes.txt"]})

    conflict = _runner_post(
        client,
        runner,
        run_id,
        "checkpoints/1/merge",
        {"outcome": "conflict", "conflicts": [{"path": "notes.txt", "reason": "host changed"}]},
    )
    read = client.get(f"/api/v1/runs/{run_id}/checkpoints/1").json()

    assert conflict.json()["status"] == "waiting"
    assert read["decision"] is None
    assert read["conflicts"] == [{"path": "notes.txt", "reason": "host changed"}]


def test_a_decided_checkpoint_cannot_be_rejected_and_an_undecided_one_can(
    client: TestClient, register: Register, spec_body: dict[str, Any], mount_body: dict[str, Any]
) -> None:
    runner, run_id = _started(client, register, spec_body, mount_body)
    _reported(client, runner, run_id, [NOTES])
    client.post(f"/api/v1/runs/{run_id}/checkpoints/1/merge", json={"paths": ["notes.txt"]})

    refused = client.post(f"/api/v1/runs/{run_id}/checkpoints/1/reject")
    _applied(client, runner, run_id, 1, ["notes.txt"])
    _reported(client, runner, run_id, [NOTES])
    rejected = client.post(f"/api/v1/runs/{run_id}/checkpoints/2/reject")

    assert refused.status_code == 409
    assert refused.json()["error"] == "checkpoint_not_waiting"
    assert rejected.json()["status"] == "rejected"


def test_the_stop_cancels_an_undecided_checkpoint_and_the_end_cancels_any(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    mount_body: dict[str, Any],
    session: Session,
) -> None:
    runner, run_id = _started(client, register, spec_body, mount_body)
    _reported(client, runner, run_id, [NOTES])
    client.post(f"/api/v1/runs/{run_id}/checkpoints/1/merge", json={"paths": ["notes.txt"]})
    _applied(client, runner, run_id, 1, ["notes.txt"])
    _reported(client, runner, run_id, [NOTES])
    client.post(f"/api/v1/runs/{run_id}/checkpoints/2/merge", json={"paths": ["notes.txt"]})

    _move(client, runner, run_id, S.STARTED, S.STOPPING)
    kept = client.get(f"/api/v1/runs/{run_id}/checkpoints/2").json()["status"]
    _runner_post(
        client,
        runner,
        run_id,
        "transition",
        {"expected": S.STOPPING, "target": S.FAILED, "reason": "alpha"},
    )
    ended = client.get(f"/api/v1/runs/{run_id}/checkpoints/2").json()["status"]

    assert kept == "waiting"
    assert ended == "cancelled"
    assert _events(session, "checkpoint_cancelled") == [{"seq": 2, "status": "waiting"}]


def test_a_stop_while_collecting_cancels_the_checkpoint(
    client: TestClient, register: Register, spec_body: dict[str, Any], mount_body: dict[str, Any]
) -> None:
    runner, run_id = _started(client, register, spec_body, mount_body)
    _request(client, run_id)
    _runner_post(client, runner, run_id, "checkpoints/1/collecting", {})

    _move(client, runner, run_id, S.STARTED, S.STOPPING)
    late = _runner_post(client, runner, run_id, "checkpoints/1/diff", {"entries": [NOTES]})

    assert client.get(f"/api/v1/runs/{run_id}/checkpoints/1").json()["status"] == "cancelled"
    assert late.status_code == 409


def test_a_failed_checkpoint_keeps_its_reason(
    client: TestClient, register: Register, spec_body: dict[str, Any], mount_body: dict[str, Any]
) -> None:
    runner, run_id = _started(client, register, spec_body, mount_body)
    _request(client, run_id)

    failed = _runner_post(
        client, runner, run_id, "checkpoints/1/fail", {"reason": "guest_not_frozen"}
    )

    assert failed.json()["status"] == "failed"
    assert failed.json()["reason"] == "guest_not_frozen"
    assert _request(client, run_id).status_code == 201


def test_another_runner_cannot_report_a_checkpoint(
    client: TestClient, register: Register, spec_body: dict[str, Any], mount_body: dict[str, Any]
) -> None:
    _, run_id = _started(client, register, spec_body, mount_body)
    _request(client, run_id)
    other = register("beta")
    beat = client.post(
        f"/api/v1/runners/{other['runner_id']}/heartbeat",
        json={"capacity": 1},
        headers=_bearer(other),
    )
    other["lease_id"] = beat.json()["lease"]["id"]

    forged = _runner_post(client, other, run_id, "checkpoints/1/collecting", {})

    assert forged.status_code == 404


def test_deleting_a_run_takes_its_checkpoints(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    mount_body: dict[str, Any],
    session: Session,
) -> None:
    runner, run_id = _started(client, register, spec_body, mount_body)
    _request(client, run_id)
    _runner_post(
        client,
        runner,
        run_id,
        "transition",
        {"expected": S.STARTED, "target": S.FAILED, "reason": "alpha"},
    )

    assert client.delete(f"/api/v1/runs/{run_id}").status_code == 204
    assert session.exec(select(RunCheckpoint).where(RunCheckpoint.run_id == run_id)).all() == []


def test_every_table_naming_a_run_is_cleared_with_it_or_kept_as_history() -> None:
    naming = {name for name, table in SQLModel.metadata.tables.items() if "run_id" in table.columns}
    cleared = {model.__tablename__ for model in runs.RUN_DEPENDENTS}

    assert naming - cleared == {"audit_events"}


def test_an_entry_of_a_checkpoint_is_read_through_the_runner_socket(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    mount_body: dict[str, Any],
    session: Session,
) -> None:
    runner, run_id = _started(client, register, spec_body, mount_body)
    _reported(client, runner, run_id, [NOTES])
    cast(FastAPI, client.app).dependency_overrides[require_operator_connection] = lambda: OPERATOR
    held = client.websocket_connect(
        f"/api/v1/runners/{runner['runner_id']}/content", headers=_bearer(runner)
    )
    path = f"/api/v1/runs/{run_id}/checkpoints/1/entries/0/content"

    with held as runner_socket, client.websocket_connect(path) as viewer:
        viewer.send_text(json.dumps({"side": "agent", "offset": 0, "length": 4}))
        ask = json.loads(runner_socket.receive_text())
        runner_socket.send_bytes(ask["id"].to_bytes(8, "big") + (1).to_bytes(8, "big") + b"a")
        piece = viewer.receive_bytes()

    assert {key: ask[key] for key in ("run_id", "checkpoint", "index", "side")} == {
        "run_id": run_id,
        "checkpoint": 1,
        "index": 0,
        "side": "agent",
    }
    assert piece.endswith(b"a")
    assert _events(session, "checkpoint_content_viewed") == [
        {"seq": 1, "path": "notes.txt", "index": 0}
    ]
