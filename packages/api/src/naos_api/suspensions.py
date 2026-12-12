from collections.abc import Sequence

from sqlmodel import Session, col, delete, select

from naos_api import audit
from naos_api.errors import CheckpointOpenError, NotFoundError, SuspendRunError
from naos_api.lifecycle import CHECKPOINT_OPEN, RunStatus
from naos_api.models import Run, RunCheckpoint, RunSuspension


def _started(session: Session, run_id: str) -> Run:
    # The Run row is held, so a checkpoint request cannot slip in between the checks.
    run = session.exec(select(Run).where(col(Run.id) == run_id).with_for_update()).first()
    if run is None:
        raise NotFoundError(f"run {run_id} does not exist", code="run_not_found")
    if run.status is not RunStatus.STARTED:
        raise SuspendRunError(f"run {run_id} is {run.status}")
    return run


def suspend(session: Session, run_id: str, by: str, now: int) -> None:
    _started(session, run_id)
    if session.get(RunSuspension, run_id) is not None:
        session.commit()
        return
    checkpoint = session.exec(
        select(RunCheckpoint.seq).where(
            col(RunCheckpoint.run_id) == run_id, col(RunCheckpoint.status).in_(CHECKPOINT_OPEN)
        )
    ).first()
    if checkpoint is not None:
        raise CheckpointOpenError(f"run {run_id} has checkpoint {checkpoint} open")
    session.add(RunSuspension(run_id=run_id, suspended_by=by, suspended_at=now))
    audit.record(session, "run_suspended", actor="operator", run_id=run_id)
    session.commit()


def resume(session: Session, run_id: str) -> None:
    _started(session, run_id)
    resumed = session.exec(delete(RunSuspension).where(col(RunSuspension.run_id) == run_id))
    if resumed.rowcount:
        audit.record(session, "run_resumed", actor="operator", run_id=run_id)
    session.commit()


def of_runs(session: Session, run_ids: Sequence[str]) -> dict[str, RunSuspension]:
    if not run_ids:
        return {}
    rows = session.exec(select(RunSuspension).where(col(RunSuspension.run_id).in_(run_ids)))
    return {row.run_id: row for row in rows}


def suspended(session: Session, run_id: str) -> bool:
    return session.get(RunSuspension, run_id) is not None
