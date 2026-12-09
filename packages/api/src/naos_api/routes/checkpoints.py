from typing import Annotated, Any, Self

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel

from naos_api import checkpoints, merges
from naos_api.auth import Requires
from naos_api.clock import NowDep
from naos_api.features import Feature
from naos_api.models import MAX_INT, RunCheckpoint
from naos_api.routes.deps import SessionDep
from naos_api.routes.runs import MergeDecisionIn

Seq = Annotated[int, Path(ge=1, le=MAX_INT)]


class CheckpointSummary(BaseModel):
    run_id: str
    seq: int
    status: str
    changed: int | None
    sensitive: int | None
    skipped_before: int | None
    conflicts: int
    decided: bool
    reason: str | None
    created_at: int
    updated_at: int

    @classmethod
    def of(cls, checkpoint: RunCheckpoint) -> Self:
        changed = None if checkpoint.entries is None else merges.live(checkpoint.entries)

        def count(flag: str) -> int | None:
            return None if changed is None else sum(1 for entry in changed if entry.get(flag))

        return cls(
            run_id=checkpoint.run_id,
            seq=checkpoint.seq,
            status=checkpoint.status,
            changed=None if changed is None else len(changed),
            sensitive=count("sensitive"),
            skipped_before=count("skipped_before"),
            conflicts=len(checkpoint.conflicts or []),
            decided=checkpoint.decision is not None,
            reason=checkpoint.reason,
            created_at=checkpoint.created_at,
            updated_at=checkpoint.updated_at,
        )


class CheckpointRead(BaseModel):
    run_id: str
    seq: int
    status: str
    entries: list[dict[str, Any]] | None
    decision: dict[str, Any] | None
    conflicts: list[dict[str, Any]] | None
    report: dict[str, Any] | None
    reason: str | None
    created_at: int
    updated_at: int

    @classmethod
    def of(cls, checkpoint: RunCheckpoint) -> Self:
        return cls.model_validate(checkpoint, from_attributes=True)


router = APIRouter()


@router.post(
    "/runs/{run_id}/checkpoints",
    status_code=201,
    dependencies=[Depends(Requires(Feature.RUNS_MERGE))],
)
def request_checkpoint(run_id: str, session: SessionDep, now: NowDep) -> CheckpointRead:
    return CheckpointRead.of(checkpoints.request(session, run_id, now))


@router.get("/runs/{run_id}/checkpoints")
def list_checkpoints(run_id: str, session: SessionDep) -> list[CheckpointSummary]:
    return [CheckpointSummary.of(item) for item in checkpoints.list_of(session, run_id)]


@router.get("/runs/{run_id}/checkpoints/{seq}")
def get_checkpoint(run_id: str, seq: Seq, session: SessionDep) -> CheckpointRead:
    return CheckpointRead.of(checkpoints.get(session, run_id, seq))


@router.post(
    "/runs/{run_id}/checkpoints/{seq}/merge",
    dependencies=[Depends(Requires(Feature.RUNS_MERGE))],
)
def decide_checkpoint(
    run_id: str, seq: Seq, body: MergeDecisionIn, session: SessionDep, now: NowDep
) -> CheckpointRead:
    checkpoint = checkpoints.decide(session, run_id, seq, body.paths, body.resolutions, now)
    return CheckpointRead.of(checkpoint)


@router.post(
    "/runs/{run_id}/checkpoints/{seq}/reject",
    dependencies=[Depends(Requires(Feature.RUNS_MERGE))],
)
def reject_checkpoint(run_id: str, seq: Seq, session: SessionDep, now: NowDep) -> CheckpointRead:
    return CheckpointRead.of(checkpoints.reject(session, run_id, seq, now))
