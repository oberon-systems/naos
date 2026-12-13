import json
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from httpx import Response
from sqlmodel import Session, col, select

from naos_api.clock import now_ts
from naos_api.lifecycle import RunStatus
from naos_api.models import AuditEvent

S = RunStatus
LEASE_TTL = 60
TOKEN_TTL = 3600
ENROLLMENT_TOKEN = "enroll-alpha-" + "0" * 32
Register = Callable[..., dict[str, str]]
CreateRun = Callable[[str], str]
Advance = Callable[[int], None]
ALPHA_VALUE = "secret-alpha-value"


def _bearer(runner: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {runner['token']}"}


def _heartbeat(client: TestClient, runner: dict[str, str]) -> None:
    response = client.post(
        f"/api/v1/runners/{runner['runner_id']}/heartbeat",
        json={"capacity": 1},
        headers=_bearer(runner),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    runner["lease_id"] = body["lease"]["id"]
    if body["token"]:
        runner["token"] = body["token"]["value"]


def _runner_post(
    client: TestClient, runner: dict[str, str], run_id: str, action: str, body: dict[str, Any]
) -> None:
    response = client.post(
        f"/api/v1/runners/{runner['runner_id']}/runs/{run_id}/{action}",
        json={"lease_id": runner["lease_id"], **body},
        headers=_bearer(runner),
    )
    assert response.status_code == 200, response.text


def _walk(client: TestClient, runner: dict[str, str], run_id: str, walk: list[S]) -> None:
    for expected, target in zip(walk, walk[1:], strict=False):
        _runner_post(client, runner, run_id, "transition", {"expected": expected, "target": target})


def _event(name: str, **fields: Any) -> dict[str, Any]:
    return {"id": f"evt_{uuid4().hex}", "at": now_ts(), "event": name, **fields}


def _post_events(
    client: TestClient, runner: dict[str, str], events: list[dict[str, Any]]
) -> Response:
    response: Response = client.post(
        f"/api/v1/runners/{runner['runner_id']}/events",
        json={"events": events},
        headers=_bearer(runner),
    )
    return response


# The first admin and its group are created, and audited, when the app first starts.
BOOTSTRAP = ("user_created", "group_created")


def _rows(session: Session) -> list[AuditEvent]:
    session.expire_all()
    rows = session.exec(select(AuditEvent).order_by(col(AuditEvent.seq))).all()
    return [row for row in rows if row.event not in BOOTSTRAP]


def test_operator_changes_are_recorded(
    client: TestClient, session: Session, shell_body: dict[str, Any]
) -> None:
    image = {
        "id": "image_beta",
        "version": "1.0.0",
        "digest": "sha256:" + "b" * 64,
        "url": "https://images.example.com/beta.qcow2",
    }
    assert client.post("/api/v1/images", json=image).status_code == 201
    assert client.post("/api/v1/images", json=image).status_code == 200
    policy = client.post("/api/v1/policies", json={"kind": "shell", "document": shell_body})
    secret = {"name": "alpha-token", "value": ALPHA_VALUE}
    assert client.post("/api/v1/secrets", json=secret).status_code == 201

    rows = _rows(session)
    assert [row.event for row in rows] == ["image_registered", "policy_created", "secret_created"]
    assert rows[0].data == {"image_id": "image_beta", "version": "1.0.0", "digest": image["digest"]}
    assert rows[1].data == {"policy_id": policy.json()["id"], "kind": "shell"}
    assert rows[2].data == {"name": "alpha-token"}
    assert {row.actor for row in rows} == {"operator"}


def test_run_creation_and_stop_are_recorded(
    client: TestClient, create_run: CreateRun, session: Session
) -> None:
    run_id = create_run("key-1")
    client.post(f"/api/v1/runs/{run_id}/stop")

    rows = _rows(session)
    assert [row.event for row in rows] == [
        "run_created",
        "run_queued",
        "run_stop_requested",
        "run_transition",
    ]
    assert {row.run_id for row in rows} == {run_id}
    assert rows[0].data == {"workspace": None, "profile": None}
    assert rows[1].data == {"position": 1}
    assert rows[2].data == {"status": "PENDING"}
    assert rows[3].data == {"from": "PENDING", "to": "CANCELLED", "reason": None}


def test_a_run_is_queued_behind_the_ones_waiting(
    create_run: CreateRun, register: Register, client: TestClient, session: Session
) -> None:
    runner = register()
    _heartbeat(client, runner)
    create_run("key-1")
    second = create_run("key-2")

    queued = [(row.run_id, row.data) for row in _rows(session) if row.event == "run_queued"]
    assert queued == [(second, {"position": 2})]


def test_an_assigned_run_names_its_lease_and_slot(
    create_run: CreateRun, register: Register, client: TestClient, session: Session
) -> None:
    run_id = create_run("key-1")
    runner = register()
    _heartbeat(client, runner)
    _heartbeat(client, runner)

    assigned = [row for row in _rows(session) if row.event == "run_assigned"]
    assert [(row.run_id, row.actor, row.runner_id) for row in assigned] == [
        (run_id, "system", runner["runner_id"])
    ]
    assert assigned[0].data == {"lease_id": runner["lease_id"], "slot": 1, "slots": 1}


def test_runner_lifecycle_is_recorded(
    client: TestClient,
    register: Register,
    create_run: CreateRun,
    session: Session,
    advance: Advance,
) -> None:
    run_id = create_run("key-1")
    runner = register()
    _heartbeat(client, runner)
    _walk(client, runner, run_id, [S.PENDING, S.STARTING, S.STARTED])
    first_lease = runner["lease_id"]

    advance(max(LEASE_TTL, TOKEN_TTL // 2))
    _heartbeat(client, runner)

    rows = [row for row in _rows(session) if row.event not in {"run_created", "run_queued"}]
    assert [(row.event, row.actor) for row in rows] == [
        ("runner_registered", "runner"),
        ("lease_acquired", "runner"),
        ("run_assigned", "system"),
        ("run_transition", "runner"),
        ("run_transition", "runner"),
        ("lease_expired", "system"),
        ("run_transition", "system"),
        ("lease_acquired", "runner"),
        ("token_rotated", "runner"),
    ]
    assert {row.runner_id for row in rows} == {runner["runner_id"]}
    assert rows[5].data == {"lease_id": first_lease}
    assert rows[6].data["to"] == "FAILED"
    assert rows[7].data == {"lease_id": runner["lease_id"]}


def test_issued_credentials_are_recorded_by_name(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    mcp_body: dict[str, Any],
    session: Session,
) -> None:
    client.post("/api/v1/secrets", json={"name": "alpha-token", "value": ALPHA_VALUE})
    policy = client.post("/api/v1/policies", json={"kind": "mcp", "document": mcp_body}).json()
    spec_body["mcp"] = {"policy": policy["id"]}
    run = client.post("/api/v1/runs", json=spec_body, headers={"Idempotency-Key": "k"}).json()
    runner = register()
    _heartbeat(client, runner)
    client.get(f"/api/v1/runners/{runner['runner_id']}/runs", headers=_bearer(runner))

    issued = [row for row in _rows(session) if row.event == "credentials_issued"]
    assert [(row.run_id, row.data["names"]) for row in issued] == [(run["id"], ["alpha-token"])]
    assert issued[0].data["ttl"] > 0


def test_runner_events_are_validated(
    client: TestClient, register: Register, create_run: CreateRun, session: Session
) -> None:
    run_id = create_run("key-1")
    runner = register()
    _heartbeat(client, runner)
    other = register("beta")
    stranger = create_run("key-2")

    unknown = _event("vm_exploded", run_id=run_id)
    extra = _event("run_claimed", run_id=run_id, note="x")
    typed = _event("lease_fenced", vms="2")
    long = _event(
        "mcp_call",
        run_id=run_id,
        server="alpha",
        tool="t" * 300,
        resource="none",
        decision="deny",
        duration_ms=0,
        category="denied",
        rule="none",
    )
    digit = {**long, "id": _event("mcp_call")["id"], "tool": "fetch", "rule": "\u00b2"}
    nameless = {"at": now_ts(), "event": "run_claimed", "run_id": run_id}
    kept = _event("lease_fenced", vms=1)
    mixed = _post_events(client, runner, [unknown, extra, typed, long, digit, nameless, kept])
    assert mixed.json() == {
        "accepted": 1,
        "refused": [unknown["id"], extra["id"], typed["id"], long["id"], digit["id"]],
    }

    mine = _event("run_claimed", run_id=run_id)
    foreign = _event("run_claimed", run_id=stranger)
    accepted = _post_events(client, runner, [mine, foreign, mine])
    assert accepted.json() == {"accepted": 1, "refused": [foreign["id"]]}
    again = _post_events(client, runner, [mine])
    assert again.json() == {"accepted": 0, "refused": []}
    assert _post_events(client, other, [mine]).json()["refused"] == [mine["id"]]

    stored = [row for row in _rows(session) if row.source == "runner"]
    assert sorted((row.id, row.run_id, row.runner_id) for row in stored) == sorted(
        [(kept["id"], None, runner["runner_id"]), (mine["id"], run_id, runner["runner_id"])]
    )
    refusals = [row for row in _rows(session) if row.event == "runner_events_refused"]
    assert [(row.actor, row.runner_id, row.data) for row in refusals] == [
        ("runner", runner["runner_id"], {"count": 6}),
        ("runner", runner["runner_id"], {"count": 1}),
        ("runner", other["runner_id"], {"count": 1}),
    ]


def test_a_runner_event_keeps_when_it_reached_the_api(
    client: TestClient, register: Register, session: Session
) -> None:
    runner = register()
    written = _event("lease_fenced", vms=1) | {"at": now_ts() - 30}
    _post_events(client, runner, [written])

    row = client.get(f"/api/v1/audit/{written['id']}").json()
    assert row["at"] == written["at"]
    assert row["received_at"] - row["at"] >= 30
    api_row = client.get("/api/v1/audit", params={"event": "runner_registered"}).json()[0]
    assert api_row["received_at"] == api_row["at"]
    assert client.get(f"/api/v1/audit/evt_{'0' * 32}").status_code == 404


def test_model_calls_are_typed(
    client: TestClient, register: Register, create_run: CreateRun
) -> None:
    run_id = create_run("key-1")
    runner = register()
    _heartbeat(client, runner)
    call = {
        "run_id": run_id,
        "provider": "alpha",
        "model": "alpha-mini",
        "input_tokens": 12,
        "output_tokens": 3,
        "decision": "allow",
        "duration_ms": 40,
        "category": "none",
    }

    accepted = _post_events(client, runner, [_event("model_call", **call)])
    prompt = _event("model_call", **call, prompt="hello")
    negative = _event("model_call", **(call | {"input_tokens": -1}))
    refused = _post_events(client, runner, [prompt, negative])

    assert accepted.json() == {"accepted": 1, "refused": []}
    assert refused.json() == {"accepted": 0, "refused": [prompt["id"], negative["id"]]}


def test_a2a_and_sandbox_events_are_typed(
    client: TestClient, register: Register, create_run: CreateRun
) -> None:
    run_id = create_run("key-1")
    runner = register()
    _heartbeat(client, runner)
    task = {"run_id": run_id, "peer": "sandbox", "skill": "exec", "task": "a2a_" + "0" * 32}

    accepted = _post_events(
        client,
        runner,
        [
            _event("a2a_policy_configured", run_id=run_id),
            _event("sandbox_started", run_id=run_id, sandbox="alpha"),
            _event("a2a_task_sent", **task),
            _event("a2a_task_ended", **task, state="TASK_STATE_COMPLETED"),
            _event("sandbox_failed", run_id=run_id, sandbox="alpha", reason="gone"),
            _event("sandbox_stopped", run_id=run_id, sandbox="alpha"),
        ],
    )
    forged = _event("a2a_task_sent", **(task | {"task": "a2a-../x"}))
    refused = _post_events(client, runner, [forged])

    assert accepted.json() == {"accepted": 6, "refused": []}
    assert refused.json() == {"accepted": 0, "refused": [forged["id"]]}


def test_runner_events_need_runner_credentials(client: TestClient, register: Register) -> None:
    runner = register()
    response = client.post(
        f"/api/v1/runners/{runner['runner_id']}/events",
        json={"events": [_event("lease_fenced", vms=1)]},
        headers={"Authorization": f"Bearer {ENROLLMENT_TOKEN}"},
    )
    assert response.status_code == 401


def test_a_run_is_reconstructed_from_its_timeline(
    client: TestClient, register: Register, spec_body: dict[str, Any], session: Session
) -> None:
    created = client.post("/api/v1/runs", json=spec_body, headers={"Idempotency-Key": "key-1"})
    run_id = created.json()["id"]
    runner = register()
    _heartbeat(client, runner)
    _walk(client, runner, run_id, [S.PENDING, S.STARTING])
    vm = {"run_id": run_id, "vm_id": "vm_alpha"}
    _post_events(client, runner, [_event("vm_created", **vm)])
    _walk(client, runner, run_id, [S.STARTING, S.STARTED, S.STOPPING, S.COLLECTING])
    entries = [{"path": "notes.txt", "change": "created", "kind": "file", "size": 1}]
    _post_events(
        client, runner, [_event("workspace_collected", run_id=run_id, entries=1, rejected=0)]
    )
    _runner_post(client, runner, run_id, "diff", {"entries": entries})
    client.post(f"/api/v1/runs/{run_id}/merge", json={"paths": ["notes.txt"]})
    _runner_post(client, runner, run_id, "merge", {"outcome": "applied", "applied": ["notes.txt"]})
    _post_events(client, runner, [_event("changes_archived", **vm)])

    timeline = client.get(f"/api/v1/runs/{run_id}/events").json()
    steps = [
        (row["event"], row["data"].get("to")) if row["event"] == "run_transition" else row["event"]
        for row in timeline
    ]
    assert steps == [
        "run_created",
        "run_queued",
        "run_assigned",
        ("run_transition", "STARTING"),
        "vm_created",
        ("run_transition", "STARTED"),
        ("run_transition", "STOPPING"),
        ("run_transition", "COLLECTING"),
        "workspace_collected",
        "diff_reported",
        ("run_transition", "WAITING_MERGE"),
        "merge_decided",
        "merge_reported",
        ("run_transition", "COMPLETED"),
        "changes_archived",
    ]
    assert timeline[4]["vm_id"] == "vm_alpha" and timeline[4]["source"] == "runner"
    assert client.get("/api/v1/runs/run_missing/events").status_code == 404

    audit = client.get("/api/v1/audit", params={"runner_id": runner["runner_id"], "limit": 4})
    page = audit.json()
    assert len(page) == 4
    rest = client.get("/api/v1/audit", params={"after": page[-1]["seq"], "event": "vm_created"})
    assert [row["event"] for row in rest.json()] == ["vm_created"]
    both = client.get(
        "/api/v1/audit", params={"run_id": run_id, "event": ["vm_created", "changes_archived"]}
    )
    assert [row["event"] for row in both.json()] == ["vm_created", "changes_archived"]
    assert client.get("/api/v1/audit", params={"run_id": "run_missing"}).json() == []


def test_the_summary_counts_the_last_day(
    client: TestClient,
    register: Register,
    create_run: CreateRun,
    session: Session,
    advance: Advance,
    clock: Callable[[], int],
) -> None:
    advance(now_ts() - clock())
    run_id = create_run("key-1")
    runner = register()
    _heartbeat(client, runner)
    net = {"run_id": run_id, "protocol": "https", "host": "registry.example.com", "rule": "none"}
    shell = {"run_id": run_id, "capability": "read_file", "path": "/workspace/a"}
    mcp = {
        "run_id": run_id,
        "server": "alpha",
        "tool": "search",
        "resource": "",
        "duration_ms": 3,
        "category": "read",
        "rule": "0",
    }
    model = {
        "run_id": run_id,
        "provider": "alpha",
        "model": "alpha-mini",
        "input_tokens": 0,
        "output_tokens": 0,
        "duration_ms": 1,
    }
    old = _event("network_denied", **net, reason="no rule") | {"at": now_ts() - 2 * 86_400}
    _post_events(
        client,
        runner,
        [
            old,
            _event("network_denied", **net, reason="no rule"),
            _event("shell_denied", **shell, reason="outside the workspace"),
            _event("mcp_call", **mcp, decision="deny"),
            _event("mcp_call", **mcp, decision="allow"),
            _event("model_call", **model, decision="deny", category="budget"),
            _event("model_call", **model, decision="deny", category="denied"),
            _event("model_call", **model, decision="allow", category="none"),
            _event("run_claimed", run_id="run_stranger"),
        ],
    )

    summary = client.get("/api/v1/audit/summary").json()
    session.expire_all()
    rows = list(session.exec(select(AuditEvent).order_by(col(AuditEvent.seq))).all())
    assert summary["total"] == len(rows)
    assert summary["last_seq"] == rows[-1].seq
    assert summary["events_24h"] == len(rows) - 1
    assert summary["sources"] == ["api", "runner"]
    assert summary["denials"] == {"network": 1, "shell": 1, "mcp": 1, "model": 2}
    assert summary["refused_24h"] == 1
    assert summary["spool_lag"] is not None and summary["spool_lag"] >= 0


def test_an_empty_trail_has_no_spool_lag(client: TestClient, session: Session) -> None:
    for row in session.exec(select(AuditEvent)).all():
        session.delete(row)
    session.commit()

    summary = client.get("/api/v1/audit/summary").json()
    assert summary == {
        "total": 0,
        "last_seq": None,
        "events_24h": 0,
        "sources": [],
        "denials": {"network": 0, "shell": 0, "mcp": 0, "model": 0},
        "refused_24h": 0,
        "spool_lag": None,
    }


def test_no_credential_reaches_the_audit_table(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    mcp_body: dict[str, Any],
    session: Session,
    advance: Advance,
) -> None:
    client.post("/api/v1/secrets", json={"name": "alpha-token", "value": ALPHA_VALUE})
    policy = client.post("/api/v1/policies", json={"kind": "mcp", "document": mcp_body}).json()
    spec_body["mcp"] = {"policy": policy["id"]}
    client.post("/api/v1/runs", json=spec_body, headers={"Idempotency-Key": "key-1"})
    runner = register()
    tokens = {runner["token"]}
    _heartbeat(client, runner)
    advance(TOKEN_TTL // 2)
    _heartbeat(client, runner)
    tokens.add(runner["token"])
    client.get(f"/api/v1/runners/{runner['runner_id']}/runs", headers=_bearer(runner))

    dump = json.dumps([row.model_dump() for row in _rows(session)])
    assert "credentials_issued" in dump and "token_rotated" in dump
    for value in [*tokens, ENROLLMENT_TOKEN, ALPHA_VALUE]:
        assert value not in dump


def test_events_for_a_run_of_a_lapsed_lease_are_refused(
    client: TestClient, register: Register, create_run: CreateRun, advance: Advance
) -> None:
    run_id = create_run("key-1")
    runner = register()
    _heartbeat(client, runner)
    advance(LEASE_TTL + 1)
    event = _event("run_claimed", run_id=run_id)

    answer = _post_events(client, runner, [event])

    assert answer.json() == {"accepted": 0, "refused": [event["id"]]}
