from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlmodel import Session, select

from naos_api.lifecycle import RunStatus
from naos_api.models import A2aRunTask, AuditEvent

S = RunStatus
Register = Callable[..., dict[str, str]]


def _bearer(runner: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {runner['token']}"}


def _policy(client: TestClient, document: dict[str, Any]) -> str:
    response = client.post("/api/v1/policies", json={"kind": "a2a", "document": document})
    assert response.status_code in (200, 201), response.text
    policy_id: str = response.json()["id"]
    return policy_id


def _run(client: TestClient, spec_body: dict[str, Any], a2a: str, key: str) -> str:
    body = {**spec_body, "a2a": {"policy": a2a}}
    response = client.post("/api/v1/runs", json=body, headers={"Idempotency-Key": key})
    assert response.status_code == 201, response.text
    run_id: str = response.json()["id"]
    return run_id


def _move(client: TestClient, runner: dict[str, str], run_id: str, expected: S, target: S) -> None:
    body = {"lease_id": runner["lease_id"], "expected": expected, "target": target}
    if target is S.FAILED:
        body["reason"] = "alpha"
    moved = client.post(
        f"/api/v1/runners/{runner['runner_id']}/runs/{run_id}/transition",
        json=body,
        headers=_bearer(runner),
    )
    assert moved.status_code == 200, moved.text


def _beat(client: TestClient, runner: dict[str, str], capacity: int) -> None:
    beat = client.post(
        f"/api/v1/runners/{runner['runner_id']}/heartbeat",
        json={"capacity": capacity},
        headers=_bearer(runner),
    )
    assert beat.status_code == 200, beat.text
    runner["lease_id"] = beat.json()["lease"]["id"]


def _start(client: TestClient, runner: dict[str, str], *run_ids: str) -> None:
    _beat(client, runner, len(run_ids))
    for run_id in run_ids:
        _move(client, runner, run_id, S.PENDING, S.STARTING)
        _move(client, runner, run_id, S.STARTING, S.STARTED)


def _at(runner: dict[str, str], run_id: str, rest: str = "") -> str:
    return f"/api/v1/runners/{runner['runner_id']}/runs/{run_id}/a2a{rest}"


def _send(
    client: TestClient, runner: dict[str, str], run_id: str, peer: str = "rev", text: str = "hi"
) -> Response:
    response: Response = client.post(
        _at(runner, run_id, "/tasks"), json={"peer": peer, "text": text}, headers=_bearer(runner)
    )
    return response


def _report(
    client: TestClient, runner: dict[str, str], run_id: str, task_id: str, body: dict[str, Any]
) -> Response:
    response: Response = client.put(
        _at(runner, run_id, f"/served/{task_id}"), json=body, headers=_bearer(runner)
    )
    return response


def _served(client: TestClient, runner: dict[str, str], run_id: str) -> list[dict[str, Any]]:
    response = client.get(f"/api/v1/runners/{runner['runner_id']}/runs", headers=_bearer(runner))
    assert response.status_code == 200, response.text
    run = next(run for run in response.json()["runs"] if run["id"] == run_id)
    tasks: list[dict[str, Any]] = run["a2a_tasks"]
    return tasks


@pytest.fixture
def pair(
    client: TestClient, register: Register, spec_body: dict[str, Any]
) -> tuple[dict[str, str], str, str, str]:
    """A started Run serving `reviewer` and a started caller its policy accepts."""
    calling = _policy(client, {"peers": [{"name": "rev", "run": "reviewer"}]})
    serving = _policy(client, {"serve": {"name": "reviewer", "accept": [calling]}})
    server = _run(client, spec_body, serving, "serving")
    caller = _run(client, spec_body, calling, "calling")
    runner = register()
    _start(client, runner, server, caller)
    return runner, server, caller, calling


def test_a_serve_is_stored_with_its_defaults_and_sorted_callers(client: TestClient) -> None:
    beta = _policy(client, {"peers": [{"name": "rev", "run": "reviewer"}]})
    alpha = _policy(client, {"peers": [{"name": "rev", "run": "reviewer"}], "max_tasks": 2})
    document = {"serve": {"name": "reviewer", "accept": [beta, alpha, beta]}}
    stored = client.get(f"/api/v1/policies/{_policy(client, document)}").json()["document"]

    assert stored == {
        "peers": [],
        "max_tasks": 4,
        "serve": {
            "name": "reviewer",
            "accept": sorted([alpha, beta]),
            "max_tasks": 1,
            "task_timeout_seconds": 600,
        },
    }


def test_a_policy_without_serve_keeps_its_document(client: TestClient) -> None:
    policy = _policy(client, {"peers": [{"name": "rev", "run": "reviewer"}]})
    stored = client.get(f"/api/v1/policies/{policy}").json()["document"]

    assert stored == {"peers": [{"name": "rev", "run": "reviewer"}], "max_tasks": 4}


@pytest.mark.parametrize(
    ("document", "code"),
    [
        ({"peers": []}, None),
        ({"serve": {"name": "reviewer", "accept": ["a2apol_" + "f" * 32]}}, "policy_not_found"),
        ({"peers": [{"name": "rev", "run": "reviewer", "skills": ["exec"]}]}, None),
    ],
)
def test_a_bad_serve_or_run_peer_is_refused(
    client: TestClient, document: dict[str, Any], code: str | None
) -> None:
    response = client.post("/api/v1/policies", json={"kind": "a2a", "document": document})

    assert response.status_code == 422
    assert response.json().get("error") == code


def test_a_policy_cannot_call_the_name_it_serves(client: TestClient) -> None:
    caller = _policy(client, {"peers": [{"name": "rev", "run": "reviewer"}]})
    document = {
        "peers": [{"name": "rev", "run": "reviewer"}],
        "serve": {"name": "reviewer", "accept": [caller]},
    }
    response = client.post("/api/v1/policies", json={"kind": "a2a", "document": document})

    assert response.status_code == 422
    assert response.json()["error"] == "a2a_serves_itself"


def test_an_accepted_policy_cannot_be_deleted(client: TestClient) -> None:
    caller = _policy(client, {"peers": [{"name": "rev", "run": "reviewer"}]})
    _policy(client, {"serve": {"name": "reviewer", "accept": [caller]}})

    assert client.delete(f"/api/v1/policies/{caller}").status_code == 409


def test_a_task_goes_to_the_serving_run_and_its_answer_back(
    client: TestClient, session: Session, pair: tuple[dict[str, str], str, str, str]
) -> None:
    runner, server, caller, _ = pair
    sent = _send(client, runner, caller, text="review alpha")
    task_id = sent.json()["id"]
    handed = _served(client, runner, server)
    working = _report(client, runner, server, task_id, {"state": "working"})
    done = _report(client, runner, server, task_id, {"state": "completed", "output": "looks fine"})
    read = client.get(_at(runner, caller, f"/tasks/{task_id}"), headers=_bearer(runner))

    assert sent.status_code == 201
    assert sent.json()["state"] == "submitted" and sent.json()["served"] == "reviewer"
    assert handed == [
        {
            "id": task_id,
            "state": "submitted",
            "text": "review alpha",
            "data": None,
            "cancel": False,
            "timeout_seconds": 600,
        }
    ]
    assert working.json()["state"] == "working"
    assert done.json()["state"] == "completed"
    assert read.json()["output"] == "looks fine" and read.json()["ended_at"] is not None
    assert _served(client, runner, server) == []
    events = [
        event
        for event in session.exec(select(AuditEvent)).all()
        if event.event.startswith("a2a_run_task")
    ]
    assert [event.event for event in events] == [
        "a2a_run_task_sent",
        "a2a_run_task_taken",
        "a2a_run_task_ended",
    ]
    assert all("review alpha" not in str(event.data) for event in events)


def test_a_caller_the_serve_does_not_accept_is_refused(
    client: TestClient, register: Register, spec_body: dict[str, Any], pair: Any
) -> None:
    runner, server, _, _ = pair
    stranger = _policy(client, {"peers": [{"name": "rev", "run": "reviewer"}], "max_tasks": 3})
    other = _run(client, spec_body, stranger, "stranger")
    second = register("beta")
    _start(client, second, other)

    refused = _send(client, second, other)

    assert refused.status_code == 409
    assert refused.json()["error"] == "a2a_run_unaccepted"
    assert _served(client, runner, server) == []


def test_a_name_nobody_serves_and_an_unknown_peer_are_refused(
    client: TestClient, register: Register, spec_body: dict[str, Any]
) -> None:
    calling = _policy(client, {"peers": [{"name": "rev", "run": "reviewer"}]})
    caller = _run(client, spec_body, calling, "lonely")
    runner = register()
    _start(client, runner, caller)

    unserved = _send(client, runner, caller)
    unknown = _send(client, runner, caller, peer="gamma")

    assert unserved.status_code == 409 and unserved.json()["error"] == "a2a_run_unserved"
    assert unknown.status_code == 422 and unknown.json()["error"] == "a2a_peer_unknown"


def test_a_serving_run_takes_no_more_than_its_max_tasks(
    client: TestClient, pair: tuple[dict[str, str], str, str, str]
) -> None:
    runner, _, caller, _ = pair

    assert _send(client, runner, caller).status_code == 201
    busy = _send(client, runner, caller)

    assert busy.status_code == 409 and busy.json()["error"] == "a2a_run_busy"


def test_cancel_ends_a_waiting_task_and_flags_a_working_one(
    client: TestClient, pair: tuple[dict[str, str], str, str, str]
) -> None:
    runner, server, caller, _ = pair
    waiting = _send(client, runner, caller).json()["id"]
    first = client.post(_at(runner, caller, f"/tasks/{waiting}/cancel"), headers=_bearer(runner))
    working = _send(client, runner, caller).json()["id"]
    _report(client, runner, server, working, {"state": "working"})
    second = client.post(_at(runner, caller, f"/tasks/{working}/cancel"), headers=_bearer(runner))
    flagged = _served(client, runner, server)
    ended = _report(client, runner, server, working, {"state": "canceled"})

    assert first.json()["state"] == "canceled"
    assert second.json()["state"] == "working"
    assert [task["cancel"] for task in flagged] == [True]
    assert ended.json()["state"] == "canceled"


def test_a_task_of_a_serving_run_that_stopped_fails(
    client: TestClient, pair: tuple[dict[str, str], str, str, str]
) -> None:
    runner, server, caller, _ = pair
    task_id = _send(client, runner, caller).json()["id"]
    _move(client, runner, server, S.STARTED, S.FAILED)

    read = client.get(_at(runner, caller, f"/tasks/{task_id}"), headers=_bearer(runner))

    assert read.json()["state"] == "failed"
    assert read.json()["error"] == "the serving run stopped"


def test_a_task_past_its_time_fails(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    advance: Callable[[int], None],
) -> None:
    calling = _policy(client, {"peers": [{"name": "rev", "run": "reviewer"}]})
    serve = {"name": "reviewer", "accept": [calling], "task_timeout_seconds": 30}
    server = _run(client, spec_body, _policy(client, {"serve": serve}), "quick")
    caller = _run(client, spec_body, calling, "patient")
    runner = register()
    _start(client, runner, server, caller)
    task_id = _send(client, runner, caller).json()["id"]
    # The lease lasts 60 s, so the runner beats while the task waits out 30 s and the grace.
    for _ in range(2):
        advance(46)
        _beat(client, runner, 2)

    read = client.get(_at(runner, caller, f"/tasks/{task_id}"), headers=_bearer(runner))

    assert read.json()["state"] == "failed" and read.json()["error"] == "the task timed out"


def test_another_runner_cannot_read_or_report_a_task(
    client: TestClient, register: Register, pair: tuple[dict[str, str], str, str, str]
) -> None:
    runner, server, caller, _ = pair
    task_id = _send(client, runner, caller).json()["id"]
    other = register("beta")

    read = client.get(_at(other, caller, f"/tasks/{task_id}"), headers=_bearer(other))
    reported = _report(client, other, server, task_id, {"state": "completed"})

    assert read.status_code == 409 and reported.status_code == 409


def test_deleting_a_run_clears_the_tasks_it_sent_and_served(
    client: TestClient, session: Session, pair: tuple[dict[str, str], str, str, str]
) -> None:
    runner, server, caller, _ = pair
    _send(client, runner, caller)
    for run_id in (server, caller):
        _move(client, runner, run_id, S.STARTED, S.FAILED)
    assert client.delete(f"/api/v1/runs/{server}").status_code == 204

    assert session.exec(select(A2aRunTask)).all() == []


def test_a_run_shows_the_tasks_it_sent_and_served_without_their_words(
    client: TestClient, pair: tuple[dict[str, str], str, str, str]
) -> None:
    runner, server, caller, calling = pair
    task_id = _send(client, runner, caller, text="review alpha").json()["id"]
    _report(client, runner, server, task_id, {"state": "completed", "output": "looks fine"})
    serving = client.get(f"/api/v1/runs/{server}/a2a").json()
    calls = client.get(f"/api/v1/runs/{caller}/a2a").json()

    assert serving["serve"]["name"] == "reviewer" and serving["serve"]["accept"] == [calling]
    assert serving["peers"] == [] and calls["serve"] is None
    assert calls["policy_id"] == calling
    assert calls["peers"] == [{"name": "rev", "run": "reviewer"}]
    assert [task["sent"] for task in (serving["tasks"][0], calls["tasks"][0])] == [False, True]
    assert calls["tasks"][0]["state"] == "completed" and calls["tasks"][0]["id"] == task_id
    assert "review alpha" not in str(calls) and "looks fine" not in str(serving)
    assert client.get("/api/v1/runs/run_missing/a2a").status_code == 404
