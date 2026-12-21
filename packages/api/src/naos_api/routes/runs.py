from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field, model_validator
from sqlmodel import Session

from naos_api import a2a_runs, consoles, gates, grants, merges, runs, suspensions
from naos_api.a2a import run_peers, served
from naos_api.auth import Requires
from naos_api.clock import NowDep
from naos_api.features import Feature
from naos_api.lifecycle import RunStatus
from naos_api.models import MAX_INT, A2aRunTask, Merge, Run, RunPolicy
from naos_api.routes.deps import IdempotencyKey, SessionDep
from naos_api.spec import PolicyId, PolicyKind, PolicyName, RunSpec, StrictModel
from naos_api.users import Principal

MergePath = Annotated[str, Field(min_length=1, max_length=4096)]
RunState = Literal["active", "queued", "waiting_merge", "failed"]
Operator = Annotated[Principal, Depends(Requires(Feature.RUNS_OPERATE))]


class RunnerRef(BaseModel):
    id: str
    name: str


class MergeSummary(BaseModel):
    changed: int
    conflicts: int


class PolicyChangeRead(BaseModel):
    seq: int
    kind: PolicyKind
    policy_id: str | None
    previous_id: str | None
    document: dict[str, Any] | None
    created_at: int

    @classmethod
    def of(cls, change: RunPolicy) -> Self:
        return cls.model_validate(change, from_attributes=True)


class PolicyChangeIn(StrictModel):
    kind: PolicyKind
    policy_id: PolicyId | None = None
    document: runs.Edited | None = None
    save: bool = False
    name: PolicyName | None = None

    @model_validator(mode="after")
    def _one_source(self) -> Self:
        if (self.policy_id is None) == (self.document is None):
            raise ValueError("give either policy_id or document")
        if self.save and self.document is None:
            raise ValueError("only an edited document is saved")
        if self.name is not None and not self.save:
            raise ValueError("a name needs save")
        return self


class RunRead(BaseModel):
    id: str
    seq: int
    status: RunStatus
    status_reason: str | None
    spec: RunSpec
    profile_id: str | None = None
    lease_id: str | None = None
    mcp_document: dict[str, Any] | None = None
    policy_history: list[PolicyChangeRead] = []
    workspace: str | None = None
    runner: RunnerRef | None = None
    merge: MergeSummary | None = None
    grants_pending: int = 0
    suspended_at: int | None = None
    suspended_by: str | None = None
    created_at: int
    updated_at: int
    started_at: int | None = None
    finished_at: int | None = None

    @classmethod
    def of(cls, run: Run) -> Self:
        return cls(
            id=run.id,
            seq=run.seq,
            status=run.status,
            status_reason=run.status_reason,
            spec=RunSpec.model_validate(run.spec),
            profile_id=run.profile_id,
            lease_id=run.lease_id,
            mcp_document=run.mcp_document,
            created_at=run.created_at,
            updated_at=run.updated_at,
            started_at=run.started_at,
            finished_at=run.finished_at,
        )

    @classmethod
    def viewed(cls, view: runs.RunView) -> Self:
        read = cls.of(view.run)
        runner = view.runner
        return read.model_copy(
            update={
                "workspace": view.workspace,
                "runner": RunnerRef(id=runner.id, name=runner.name) if runner else None,
                "merge": None
                if view.changed is None or view.conflicts is None
                else MergeSummary(changed=view.changed, conflicts=view.conflicts),
            }
        )


class RunSummaryRead(BaseModel):
    counts: dict[RunStatus, int]
    open: int
    oldest_pending_at: int | None
    failed_24h: int
    last_failure_reason: str | None

    @classmethod
    def of(cls, summary: runs.RunSummary) -> Self:
        return cls(
            counts={status: summary.counts.get(status, 0) for status in RunStatus},
            open=summary.open,
            oldest_pending_at=summary.oldest_pending_at,
            failed_24h=summary.failed_24h,
            last_failure_reason=summary.last_failure_reason,
        )


# Never the text, the answer or the error: a task is shown by where it went and how it ended.
class RunTaskRead(BaseModel):
    id: str
    sent: bool
    peer: str
    served: str
    run_id: str
    serving_run_id: str
    state: str
    created_at: int
    ended_at: int | None

    @classmethod
    def of(cls, task: A2aRunTask, run_id: str) -> Self:
        return cls(
            id=task.id,
            sent=task.run_id == run_id,
            peer=task.peer,
            served=task.served,
            run_id=task.run_id,
            serving_run_id=task.serving_run_id,
            state=task.state,
            created_at=task.created_at,
            ended_at=task.ended_at,
        )


class RunA2aRead(BaseModel):
    policy_id: str | None
    serve: dict[str, Any] | None
    peers: list[dict[str, Any]]
    tasks: list[RunTaskRead]


class MergeRead(BaseModel):
    run_id: str
    entries: list[dict[str, Any]]
    decision: dict[str, Any] | None
    conflicts: list[dict[str, Any]] | None
    report: dict[str, Any] | None
    updated_at: int

    @classmethod
    def of(cls, merge: Merge) -> Self:
        return cls(
            run_id=merge.run_id,
            entries=merge.entries,
            decision=merge.decision,
            conflicts=merge.conflicts,
            report=merge.report,
            updated_at=merge.updated_at,
        )


class MergeDecisionIn(StrictModel):
    paths: Annotated[list[MergePath], Field(max_length=100_000)]
    resolutions: Annotated[
        dict[MergePath, Literal["skip", "take", "export"]], Field(max_length=100_000)
    ] = {}


router = APIRouter()


@router.post("/runs", status_code=201, dependencies=[Depends(Requires(Feature.RUNS_START))])
def create_run(
    spec: RunSpec,
    idempotency_key: IdempotencyKey,
    session: SessionDep,
    response: Response,
    now: NowDep,
) -> RunRead:
    run, created = runs.create_run(session, spec, idempotency_key, now=now)
    if not created:
        response.status_code = 200
    return RunRead.of(run)


@router.get("/runs")
def list_runs(
    session: SessionDep,
    run_status: Annotated[RunStatus | None, Query(alias="status")] = None,
    state: RunState | None = None,
    runner: str | None = None,
    image: str | None = None,
    profile: str | None = None,
    policy: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=MAX_INT)] = 0,
) -> list[RunRead]:
    page = runs.list_runs(session, run_status, state, limit, offset, runner, image, profile, policy)
    return _pending(session, [RunRead.viewed(view) for view in runs.view_runs(session, page)])


# Declared before /runs/{run_id}, which would otherwise take "summary" for an id.
@router.get("/runs/summary")
def run_summary(session: SessionDep) -> RunSummaryRead:
    return RunSummaryRead.of(runs.summary(session))


@router.get("/runs/{run_id}")
def get_run(run_id: str, session: SessionDep) -> RunRead:
    return _one(session, run_id)


def _pending(session: Session, reads: list[RunRead]) -> list[RunRead]:
    ids = [read.id for read in reads]
    counts = grants.pending_counts(session, ids)
    held = suspensions.of_runs(session, ids)
    return [
        read.model_copy(
            update={
                "grants_pending": counts.get(read.id, 0),
                "suspended_at": held[read.id].suspended_at if read.id in held else None,
                "suspended_by": held[read.id].suspended_by if read.id in held else None,
            }
        )
        for read in reads
    ]


def _one(session: Session, run_id: str) -> RunRead:
    run = runs.get_run(session, run_id)
    return _held(session, _pending(session, [RunRead.viewed(runs.view_runs(session, [run])[0])])[0])


def _held(session: Session, read: RunRead) -> RunRead:
    history = [PolicyChangeRead.of(change) for change in runs.policy_history(session, read.id)]
    return read.model_copy(update={"policy_history": history})


@router.post("/runs/{run_id}/policies", dependencies=[Depends(Requires(Feature.RUNS_OPERATE))])
def change_policy(run_id: str, body: PolicyChangeIn, session: SessionDep) -> RunRead:
    run = runs.change_policy(
        session, run_id, body.kind, body.policy_id, body.document, body.name, save=body.save
    )
    return _held(session, RunRead.of(run))


@router.delete(
    "/runs/{run_id}", status_code=204, dependencies=[Depends(Requires(Feature.RUNS_OPERATE))]
)
def delete_run(run_id: str, session: SessionDep) -> None:
    runs.delete_run(session, run_id)


@router.post("/runs/{run_id}/stop", dependencies=[Depends(Requires(Feature.RUNS_OPERATE))])
def stop_run(run_id: str, session: SessionDep) -> RunRead:
    return RunRead.of(runs.stop_run(session, run_id))


@router.post("/runs/{run_id}/suspend")
def suspend_run(run_id: str, principal: Operator, session: SessionDep, now: NowDep) -> RunRead:
    suspensions.suspend(session, run_id, principal.name, now)
    return _one(session, run_id)


@router.post("/runs/{run_id}/resume", dependencies=[Depends(Requires(Feature.RUNS_OPERATE))])
def resume_run(run_id: str, session: SessionDep) -> RunRead:
    suspensions.resume(session, run_id)
    return _one(session, run_id)


@router.get("/runs/{run_id}/merge")
def get_merge(run_id: str, session: SessionDep) -> MergeRead:
    return MergeRead.of(merges.get_merge(session, run_id))


@router.post("/runs/{run_id}/merge", dependencies=[Depends(Requires(Feature.RUNS_MERGE))])
def decide_merge(run_id: str, body: MergeDecisionIn, session: SessionDep, now: NowDep) -> MergeRead:
    return MergeRead.of(merges.decide(session, run_id, body.paths, body.resolutions, now))


@router.post("/runs/{run_id}/merge/reject", dependencies=[Depends(Requires(Feature.RUNS_MERGE))])
def reject_merge(run_id: str, session: SessionDep, now: NowDep) -> MergeRead:
    return MergeRead.of(merges.decide(session, run_id, [], {}, now))


@router.get("/runs/{run_id}/gates/{gate}")
def gate_summary(
    run_id: str, gate: Literal["model", "network", "shell", "mcp"], session: SessionDep
) -> gates.ModelGate | gates.NetworkGate | gates.ShellGate | gates.McpGate:
    run = runs.get_run(session, run_id)
    if gate == "network":
        return gates.network(session, run)
    if gate == "shell":
        return gates.shell(session, run)
    if gate == "mcp":
        return gates.mcp(session, run)
    return gates.model(session, run)


@router.get("/runs/{run_id}/a2a")
def run_a2a(run_id: str, session: SessionDep, now: NowDep) -> RunA2aRead:
    runs.get_run(session, run_id)
    held, tasks = a2a_runs.of_run(session, run_id, now)
    document = held.document if held else None
    return RunA2aRead(
        policy_id=held.policy_id if held else None,
        serve=served(document),
        peers=run_peers(document or {}),
        tasks=[RunTaskRead.of(task, run_id) for task in tasks],
    )


# The log is read by people, so it carries the text and not the screen.
@router.get("/runs/{run_id}/console")
def console_log(run_id: str, session: SessionDep) -> Response:
    return Response(consoles.timed(session, run_id), media_type="text/plain")
