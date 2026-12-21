"""Runs as A2A peers: the API holds every task one Run's agent hands to another Run's, so the
two may sit on different runners, and takes it only when the serving Run accepts the caller."""

from collections.abc import Sequence
from typing import Any
from uuid import uuid4

from sqlmodel import Session, col, delete, func, or_, select

from naos_api import audit
from naos_api.a2a import run_peers, served
from naos_api.errors import LeaseError, NotFoundError, PolicyError, RefusalError
from naos_api.lifecycle import RunStatus
from naos_api.models import A2aRunTask, Lease, Policy, Run, RunA2a
from naos_api.spec import PolicyKind

MAX_TEXT = 64 * 1024
MAX_ERROR = 1024
MAX_SHOWN = 20
SUBMITTED, WORKING = "submitted", "working"
COMPLETED, FAILED, CANCELED = "completed", "failed", "canceled"
OPEN = (SUBMITTED, WORKING)
ENDED = (COMPLETED, FAILED, CANCELED)
# A serving runner that went away never reports; past its timeout and this the task fails.
GRACE_SECONDS = 60


class A2aRunError(RefusalError):
    code = "a2a_run_unserved"
    status = 409


def check_accept(session: Session, document: dict[str, Any]) -> None:
    serve = served(document)
    for policy_id in serve["accept"] if serve else []:
        locked = select(Policy).where(col(Policy.id) == policy_id).with_for_update(key_share=True)
        policy = session.exec(locked).first()
        if policy is None or policy.kind != PolicyKind.A2A:
            raise PolicyError(
                f"a2a policy {policy_id} the serve accepts does not exist", code="policy_not_found"
            )


def accepting(session: Session, policy_id: str) -> list[Policy]:
    """The a2a policies whose serve accepts this policy's Runs as callers."""
    policies = session.exec(select(Policy).where(col(Policy.kind) == PolicyKind.A2A)).all()
    return [
        policy
        for policy in policies
        if policy_id in ((served(policy.document) or {}).get("accept") or [])
    ]


def _hold(session: Session, runner_id: str, run_id: str, now: int) -> Run:
    run = session.get(Run, run_id)
    lease = session.get(Lease, run.lease_id) if run is not None and run.lease_id else None
    live = lease is not None and lease.expired_at is None and lease.expires_at > now
    if run is None or lease is None or lease.runner_id != runner_id or not live:
        raise LeaseError(f"run {run_id} is not held by runner {runner_id}", code="run_not_held")
    return run


def _open(session: Session, column: Any, run_id: str) -> int:
    counted = select(func.count()).where(column == run_id, col(A2aRunTask.state).in_(OPEN))
    return int(session.exec(counted).one())


def _end(
    session: Session, task: A2aRunTask, state: str, now: int, error: str | None = None
) -> None:
    task.state, task.updated_at, task.ended_at = state, now, now
    if error is not None:
        task.error = error[:MAX_ERROR]
    session.add(task)
    audit.record(
        session,
        "a2a_run_task_ended",
        actor="system",
        run_id=task.run_id,
        task_id=task.id,
        state=state,
    )


def settle(session: Session, tasks: Sequence[A2aRunTask], now: int) -> None:
    """Ends the open tasks whose Runs stopped working or whose time ran out."""
    for task in tasks:
        if task.state not in OPEN:
            continue
        caller = session.get(Run, task.run_id)
        serving = session.get(Run, task.serving_run_id)
        if caller is None or caller.status is not RunStatus.STARTED:
            _end(session, task, CANCELED, now, "the calling run stopped")
        elif serving is None or serving.status is not RunStatus.STARTED:
            _end(session, task, FAILED, now, "the serving run stopped")
        elif now > task.created_at + task.timeout_seconds + GRACE_SECONDS:
            _end(session, task, FAILED, now, "the task timed out")


def _serving(session: Session, caller: Run, policy_id: str, name: str) -> Run:
    candidates = session.exec(
        select(Run, RunA2a)
        .join(RunA2a, col(RunA2a.run_id) == col(Run.id))
        .where(col(Run.status) == RunStatus.STARTED, col(Run.id) != caller.id)
        .order_by(col(Run.seq))
    ).all()
    serving = [(run, served(held.document)) for run, held in candidates]
    named = [(run, serve) for run, serve in serving if serve and serve["name"] == name]
    if not named:
        raise A2aRunError(f"no started run serves {name}", code="a2a_run_unserved")
    accepted = [(run, serve) for run, serve in named if policy_id in serve["accept"]]
    if not accepted:
        raise A2aRunError(
            f"no run serving {name} accepts the caller's a2a policy", code="a2a_run_unaccepted"
        )
    loads = [(run, _open(session, col(A2aRunTask.serving_run_id), run.id)) for run, _ in accepted]
    room = [
        (load, run.seq, run)
        for (run, load), (_, serve) in zip(loads, accepted, strict=True)
        if load < serve["max_tasks"]
    ]
    if not room:
        raise A2aRunError(f"every run serving {name} is busy", code="a2a_run_busy")
    return min(room, key=lambda entry: (entry[0], entry[1]))[2]


def send(
    session: Session,
    runner_id: str,
    run_id: str,
    peer: str,
    text: str,
    data: dict[str, Any] | None,
    now: int,
) -> A2aRunTask:
    caller = _hold(session, runner_id, run_id, now)
    if caller.status is not RunStatus.STARTED:
        raise A2aRunError(f"run {run_id} is not started", code="a2a_run_not_started")
    held = session.get(RunA2a, run_id)
    document = held.document if held else {}
    named = next((item for item in run_peers(document) if item["name"] == peer), None)
    if held is None or named is None:
        raise PolicyError(
            f"the a2a policy of run {run_id} has no run peer {peer}", code="a2a_peer_unknown"
        )
    if held.policy_id is None:
        raise A2aRunError(
            "an edited a2a document is accepted by no serving run", code="a2a_run_unaccepted"
        )
    if _open(session, col(A2aRunTask.run_id), run_id) >= int(document.get("max_tasks", 1)):
        raise A2aRunError(
            f"run {run_id} has as many open tasks as it may", code="a2a_tasks_too_many"
        )
    serving = _serving(session, caller, held.policy_id, named["run"])
    serve = served(session.get(RunA2a, serving.id).document)  # type: ignore[union-attr]
    task = A2aRunTask(
        id=f"a2atask_{uuid4().hex}",
        run_id=run_id,
        serving_run_id=serving.id,
        peer=peer,
        served=named["run"],
        state=SUBMITTED,
        text=text,
        data=data,
        timeout_seconds=int(serve["task_timeout_seconds"]) if serve else 600,
        created_at=now,
        updated_at=now,
    )
    session.add(task)
    audit.record(
        session,
        "a2a_run_task_sent",
        actor="runner",
        run_id=run_id,
        runner_id=runner_id,
        task_id=task.id,
        serving_run_id=serving.id,
        peer=peer,
        served=named["run"],
    )
    session.commit()
    return task


def _task(session: Session, column: Any, run_id: str, task_id: str) -> A2aRunTask:
    task = session.get(A2aRunTask, task_id)
    if task is None or getattr(task, column) != run_id:
        raise NotFoundError(f"a2a task {task_id}", code="a2a_task_not_found")
    return task


def read(session: Session, runner_id: str, run_id: str, task_id: str, now: int) -> A2aRunTask:
    _hold(session, runner_id, run_id, now)
    task = _task(session, "run_id", run_id, task_id)
    settle(session, [task], now)
    session.commit()
    return task


def cancel(session: Session, runner_id: str, run_id: str, task_id: str, now: int) -> A2aRunTask:
    _hold(session, runner_id, run_id, now)
    task = _task(session, "run_id", run_id, task_id)
    settle(session, [task], now)
    if task.state == SUBMITTED:
        _end(session, task, CANCELED, now)
    elif task.state == WORKING and not task.cancel:
        task.cancel, task.updated_at = True, now
        session.add(task)
    session.commit()
    return task


def serving_tasks(session: Session, run: Run, now: int) -> list[dict[str, Any]]:
    """The open tasks a serving Run's runner is to work on, for its desired state."""
    tasks = session.exec(
        select(A2aRunTask)
        .where(col(A2aRunTask.serving_run_id) == run.id, col(A2aRunTask.state).in_(OPEN))
        .order_by(col(A2aRunTask.created_at), col(A2aRunTask.id))
    ).all()
    settle(session, tasks, now)
    return [
        {
            "id": task.id,
            "state": task.state,
            "text": task.text,
            "data": task.data,
            "cancel": task.cancel,
            "timeout_seconds": task.timeout_seconds,
        }
        for task in tasks
        if task.state in OPEN
    ]


def of_run(session: Session, run_id: str, now: int) -> tuple[RunA2a | None, list[A2aRunTask]]:
    """What a Run's page shows: its a2a document and the latest tasks it sent or served."""
    tasks = session.exec(
        select(A2aRunTask)
        .where(or_(col(A2aRunTask.run_id) == run_id, col(A2aRunTask.serving_run_id) == run_id))
        .order_by(col(A2aRunTask.created_at).desc(), col(A2aRunTask.id))
        .limit(MAX_SHOWN)
    ).all()
    settle(session, tasks, now)
    session.commit()
    return session.get(RunA2a, run_id), list(tasks)


def report(
    session: Session,
    runner_id: str,
    run_id: str,
    task_id: str,
    state: str,
    fields: dict[str, Any],
    now: int,
) -> A2aRunTask:
    """The serving runner says where a task stands; an ended task stays as it ended."""
    _hold(session, runner_id, run_id, now)
    task = _task(session, "serving_run_id", run_id, task_id)
    settle(session, [task], now)
    if task.state in ENDED or state == task.state:
        session.commit()
        return task
    if state == WORKING:
        if task.state == SUBMITTED:
            task.state, task.updated_at = WORKING, now
            session.add(task)
            audit.record(
                session,
                "a2a_run_task_taken",
                actor="runner",
                run_id=run_id,
                runner_id=runner_id,
                task_id=task.id,
                caller_run_id=task.run_id,
            )
        session.commit()
        return task
    task.output = fields.get("output")
    task.output_data = fields.get("output_data")
    _end(session, task, state, now, fields.get("error"))
    session.commit()
    return task


def delete_served(session: Session, run_id: str) -> None:
    """A deleted Run goes with the tasks it served as well as those it sent."""
    session.exec(delete(A2aRunTask).where(col(A2aRunTask.serving_run_id) == run_id))
