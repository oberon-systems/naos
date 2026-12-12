from collections.abc import Mapping, Sequence
from typing import Any

from sqlmodel import Session, col, func, select, update

from naos_api import audit, merges, runners, runs, suspensions
from naos_api.errors import (
    CheckpointImageError,
    CheckpointOpenError,
    CheckpointPolicyError,
    CheckpointRunError,
    CheckpointStateError,
    CheckpointSuspendedError,
    CheckpointWorkspaceError,
    MergeError,
    NotFoundError,
)
from naos_api.images import service as images
from naos_api.lifecycle import CHECKPOINT_OPEN, CheckpointStatus, RunStatus
from naos_api.models import Lease, Policy, Run, RunCheckpoint
from naos_api.spec import RunSpec

C = CheckpointStatus
FILE = "file"


def _writable(session: Session, run: Run) -> bool:
    policy = session.get(Policy, run.mount_policy_id) if run.mount_policy_id else None
    if policy is None:
        return False
    workdir = policy.document["workdir"]
    return any(
        mount["guest_path"] == workdir and mount["mode"] == "rw"
        for mount in policy.document["mounts"]
    )


def open_of(session: Session, run_id: str) -> RunCheckpoint | None:
    return session.exec(
        select(RunCheckpoint).where(
            col(RunCheckpoint.run_id) == run_id, col(RunCheckpoint.status).in_(CHECKPOINT_OPEN)
        )
    ).first()


def get(session: Session, run_id: str, seq: int) -> RunCheckpoint:
    checkpoint = session.get(RunCheckpoint, (run_id, seq))
    if checkpoint is None:
        raise NotFoundError(f"run {run_id} has no checkpoint {seq}", code="checkpoint_not_found")
    return checkpoint


def list_of(session: Session, run_id: str) -> Sequence[RunCheckpoint]:
    runs.get_run(session, run_id)
    return session.exec(
        select(RunCheckpoint)
        .where(col(RunCheckpoint.run_id) == run_id)
        .order_by(col(RunCheckpoint.seq))
    ).all()


def request(session: Session, run_id: str, now: int) -> RunCheckpoint:
    # The Run row is held, so two requests cannot both find no checkpoint open.
    run = session.exec(select(Run).where(col(Run.id) == run_id).with_for_update()).first()
    if run is None:
        raise NotFoundError(f"run {run_id} does not exist", code="run_not_found")
    if run.status is not RunStatus.STARTED:
        raise CheckpointRunError(f"run {run_id} is {run.status}")
    if suspensions.suspended(session, run_id):
        raise CheckpointSuspendedError(f"run {run_id} is suspended")
    if not _writable(session, run):
        raise CheckpointWorkspaceError(f"run {run_id} has no writable workspace")
    spec = RunSpec.model_validate(run.spec)
    if spec.merge.policy == "never":
        raise CheckpointPolicyError(f"run {run_id} never merges")
    if spec.image.id not in images.checkpoints_of(session, [spec.image.id]):
        raise CheckpointImageError(f"image {spec.image.id} cannot freeze its workspace")
    if open_of(session, run_id) is not None:
        raise CheckpointOpenError(f"run {run_id} has a checkpoint open")
    last = session.exec(
        select(func.max(RunCheckpoint.seq)).where(col(RunCheckpoint.run_id) == run_id)
    ).one()
    checkpoint = RunCheckpoint(
        run_id=run_id, seq=(last or 0) + 1, status=C.REQUESTED, created_at=now, updated_at=now
    )
    session.add(checkpoint)
    seq = checkpoint.seq
    audit.record(session, "checkpoint_requested", actor="operator", run_id=run_id, seq=seq)
    session.commit()
    session.refresh(checkpoint)
    return checkpoint


def _move(
    session: Session,
    run_id: str,
    seq: int,
    expected: Sequence[str],
    now: int,
    *,
    undecided: bool = False,
    **values: Any,
) -> bool:
    statement = update(RunCheckpoint).where(
        col(RunCheckpoint.run_id) == run_id,
        col(RunCheckpoint.seq) == seq,
        col(RunCheckpoint.status).in_(expected),
    )
    if undecided:
        statement = statement.where(col(RunCheckpoint.decision).is_(None))
    return session.exec(statement.values(updated_at=now, **values)).rowcount == 1


def _owned(
    session: Session, runner_id: str, run_id: str, seq: int, lease_id: str, now: int
) -> RunCheckpoint:
    runners.owned_run(session, runner_id, run_id, lease_id, now)
    return get(session, run_id, seq)


def collecting(
    session: Session, runner_id: str, run_id: str, seq: int, lease_id: str, now: int
) -> RunCheckpoint:
    checkpoint = _owned(session, runner_id, run_id, seq, lease_id, now)
    if checkpoint.status != C.COLLECTING:
        if not _move(session, run_id, seq, [C.REQUESTED], now, status=C.COLLECTING):
            raise CheckpointStateError(f"checkpoint {seq} of run {run_id} is {checkpoint.status}")
        session.commit()
    session.refresh(checkpoint)
    return checkpoint


def report_diff(
    session: Session,
    runner_id: str,
    run_id: str,
    seq: int,
    lease_id: str,
    entries: list[dict[str, Any]],
    now: int,
) -> RunCheckpoint:
    checkpoint = _owned(session, runner_id, run_id, seq, lease_id, now)
    if checkpoint.entries is not None:
        return checkpoint
    run = runs.get_run(session, run_id)
    policy = RunSpec.model_validate(run.spec).merge.policy
    entries = merges.flag_skipped(session, run_id, entries)
    changed = merges.live(entries)
    empty: dict[str, list[str]] = {"applied": [], "skipped": [], "exported": [], "backed_up": []}
    decision = merges.policy_decision(policy, entries)
    moved = _move(
        session,
        run_id,
        seq,
        [C.COLLECTING],
        now,
        entries=entries,
        **(
            {"status": C.APPLIED, "report": empty}
            if not changed
            else {"status": C.WAITING, "decision": decision}
        ),
    )
    if not moved:
        session.rollback()
        raise CheckpointStateError(f"checkpoint {seq} of run {run_id} is {checkpoint.status}")
    audit.record(
        session,
        "checkpoint_reported",
        actor="runner",
        run_id=run_id,
        runner_id=runner_id,
        seq=seq,
        entries=len(entries),
        rejected=len(entries) - len(changed),
        sensitive=sum(1 for entry in entries if entry.get("sensitive")),
        skipped_before=sum(1 for entry in entries if entry.get("skipped_before")),
        policy=policy,
        decided=decision is not None or not changed,
    )
    session.commit()
    session.refresh(checkpoint)
    return checkpoint


def report_merge(
    session: Session,
    runner_id: str,
    run_id: str,
    seq: int,
    lease_id: str,
    report: dict[str, Any] | None,
    conflicts: list[dict[str, Any]] | None,
    now: int,
) -> RunCheckpoint:
    checkpoint = _owned(session, runner_id, run_id, seq, lease_id, now)
    if checkpoint.status == C.APPLIED and report is not None:
        return checkpoint
    if checkpoint.status != C.WAITING or checkpoint.decision is None:
        raise CheckpointStateError(
            f"checkpoint {seq} of run {run_id} has no decision to apply",
            code="checkpoint_undecided",
        )
    if report is not None:
        done: dict[str, Any] = {"status": C.APPLIED, "report": report, "conflicts": None}
        _move(session, run_id, seq, [C.WAITING], now, **done)
    else:
        _move(session, run_id, seq, [C.WAITING], now, conflicts=conflicts or [], decision=None)
    counts = {name: len(paths) for name, paths in (report or {}).items()}
    audit.record(
        session,
        "checkpoint_merged",
        actor="runner",
        run_id=run_id,
        runner_id=runner_id,
        seq=seq,
        outcome="applied" if report is not None else "conflict",
        conflicts=len(conflicts or []),
        **counts,
    )
    session.commit()
    session.refresh(checkpoint)
    return checkpoint


def fail(
    session: Session,
    runner_id: str,
    run_id: str,
    seq: int,
    lease_id: str,
    reason: str,
    now: int,
) -> RunCheckpoint:
    checkpoint = _owned(session, runner_id, run_id, seq, lease_id, now)
    if checkpoint.status == C.FAILED:
        return checkpoint
    if not _move(session, run_id, seq, list(CHECKPOINT_OPEN), now, status=C.FAILED, reason=reason):
        raise CheckpointStateError(f"checkpoint {seq} of run {run_id} is {checkpoint.status}")
    audit.record(
        session,
        "checkpoint_failed",
        actor="runner",
        run_id=run_id,
        runner_id=runner_id,
        seq=seq,
        reason=reason,
    )
    session.commit()
    session.refresh(checkpoint)
    return checkpoint


def decide(
    session: Session,
    run_id: str,
    seq: int,
    paths: Sequence[str],
    resolutions: Mapping[str, str],
    now: int,
) -> RunCheckpoint:
    checkpoint = get(session, run_id, seq)
    if checkpoint.status != C.WAITING or checkpoint.entries is None:
        raise CheckpointStateError(f"checkpoint {seq} of run {run_id} is {checkpoint.status}")
    merges.check_selection(checkpoint.entries, set(paths), resolutions)
    decision = {"paths": sorted(set(paths)), "resolutions": dict(resolutions)}
    if not _move(session, run_id, seq, [C.WAITING], now, undecided=True, decision=decision):
        session.rollback()
        raise CheckpointStateError(
            f"checkpoint {seq} of run {run_id} already has a decision", code="checkpoint_decided"
        )
    audit.record(
        session,
        "checkpoint_decided",
        actor="operator",
        run_id=run_id,
        seq=seq,
        paths=len(decision["paths"]),
        resolutions=len(decision["resolutions"]),
    )
    session.commit()
    session.refresh(checkpoint)
    return checkpoint


# A decision on its way to the host is never taken back: the runner may already be writing.
def reject(session: Session, run_id: str, seq: int, now: int) -> RunCheckpoint:
    checkpoint = get(session, run_id, seq)
    open_ = list(CHECKPOINT_OPEN)
    if not _move(session, run_id, seq, open_, now, undecided=True, status=C.REJECTED):
        raise CheckpointStateError(f"checkpoint {seq} of run {run_id} is {checkpoint.status}")
    audit.record(session, "checkpoint_rejected", actor="operator", run_id=run_id, seq=seq)
    session.commit()
    session.refresh(checkpoint)
    return checkpoint


# Recorded before a byte travels, like merges.viewed; answers the runner that holds the copy.
def viewed(session: Session, run_id: str, seq: int, index: int) -> str:
    run = runs.get_run(session, run_id)
    entries = get(session, run_id, seq).entries
    if entries is None or not 0 <= index < len(entries):
        raise NotFoundError(
            f"checkpoint {seq} of run {run_id} has no entry {index}", code="entry_not_found"
        )
    entry = entries[index]
    if entry["kind"] != FILE or entry["change"] == merges.REJECTED:
        raise MergeError(f"{entry['path']} has no content", code="entry_no_content")
    lease = session.get(Lease, run.lease_id) if run.lease_id else None
    if lease is None:
        raise NotFoundError(f"run {run_id} has no runner", code="run_no_runner")
    audit.record(
        session,
        "checkpoint_content_viewed",
        actor="operator",
        run_id=run_id,
        runner_id=lease.runner_id,
        seq=seq,
        path=entry["path"],
        index=index,
    )
    session.commit()
    return lease.runner_id
