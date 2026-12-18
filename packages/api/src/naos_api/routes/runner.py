import json
from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Body, Depends, Path, Query, Request
from pydantic import AfterValidator, BaseModel, Field, StrictInt, model_validator

from naos_api import (
    a2a_runs,
    audit,
    checkpoints,
    consoles,
    direct_consoles,
    grants,
    merges,
    runners,
    sandboxes,
)
from naos_api.a2a import PeerName
from naos_api.auth import require_enrollment, require_runner
from naos_api.clock import NowDep
from naos_api.images.agents import Console
from naos_api.lifecycle import RunStatus
from naos_api.models import MAX_INT, A2aRunTask, Lease
from naos_api.routes.checkpoints import CheckpointSummary
from naos_api.routes.deps import (
    ConsoleLimitDep,
    CredentialTtlDep,
    LeaseTtlDep,
    SessionDep,
    TokenTtlDep,
)
from naos_api.routes.runs import RunRead
from naos_api.runners import IssuedToken, RunnerPrincipal
from naos_api.runs import MAX_REASON_LENGTH
from naos_api.secrets import IssuedCredential
from naos_api.spec import Digest, ImageId, PolicyKind, RunSpec, StrictModel

PrincipalDep = Annotated[RunnerPrincipal, Depends(require_runner)]

RunnerName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
Capacity = Annotated[StrictInt, Field(ge=0, le=64)]
Reason = Annotated[str, Field(min_length=1, max_length=MAX_REASON_LENGTH)]


# Control characters would reach an operator's terminal or page, so none is accepted.
Printable = r"^[^\x00-\x1f\x7f-\x9f]+$"
Host = Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,253}$")]
Label = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")]


class PlacementIn(StrictModel):
    host: Host | None = None
    zone: Annotated[str, Field(max_length=64, pattern=Printable)] | None = None
    platform: Annotated[str, Field(max_length=128, pattern=Printable)]
    version: Annotated[str, Field(pattern=r"^[0-9A-Za-z.+-]{1,32}$")]
    labels: Annotated[list[Label], Field(max_length=16)] = []

    def placement(self) -> runners.Placement:
        return runners.Placement(
            host=self.host,
            zone=self.zone,
            platform=self.platform,
            version=self.version,
            labels=list(self.labels),
        )


class RegisterIn(StrictModel):
    name: RunnerName
    placement: PlacementIn | None = None


class DirectBeatIn(StrictModel):
    fingerprint: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class HeartbeatIn(StrictModel):
    capacity: Capacity
    interval_seconds: Annotated[StrictInt, Field(ge=1, le=3600)] | None = None
    placement: PlacementIn | None = None
    direct_console: DirectBeatIn | None = None


def _address(request: Request) -> str | None:
    return request.client.host if request.client else None


class TransitionIn(StrictModel):
    lease_id: Annotated[str, Field(max_length=64)]
    expected: RunStatus
    target: RunStatus
    reason: Reason | None = None

    @model_validator(mode="after")
    def _failure_needs_reason(self) -> Self:
        if self.target is RunStatus.FAILED and self.reason is None:
            raise ValueError("a FAILED transition requires a reason")
        return self


LeaseId = Annotated[str, Field(max_length=64)]
DiffPath = Annotated[str, Field(min_length=1, max_length=4096)]
Sha256Hex = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Mode = Annotated[StrictInt, Field(ge=0, le=0o7777)]
Note = Annotated[str, Field(min_length=1, max_length=MAX_REASON_LENGTH)]
MAX_ENTRIES = 100_000


class DiffEntryIn(StrictModel):
    path: DiffPath
    change: Literal["created", "modified", "deleted", "renamed", "rejected"]
    kind: Literal["file", "dir", "symlink", "other"]
    from_: DiffPath | None = Field(default=None, alias="from")
    size: Annotated[StrictInt, Field(ge=0)] | None = None
    sha256: Sha256Hex | None = None
    mode: Mode | None = None
    target: Annotated[str, Field(max_length=4096)] | None = None
    reason: Note | None = None
    base_sha256: Sha256Hex | None = None
    base_mode: Mode | None = None
    base_target: Annotated[str, Field(max_length=4096)] | None = None
    sensitive: bool = False


class DiffIn(StrictModel):
    lease_id: LeaseId
    entries: Annotated[list[DiffEntryIn], Field(max_length=MAX_ENTRIES)]


class ConflictIn(StrictModel):
    path: DiffPath
    reason: Note


class MergeResultIn(StrictModel):
    lease_id: LeaseId
    outcome: Literal["applied", "conflict"]
    applied: list[DiffPath] = []
    skipped: list[DiffPath] = []
    exported: list[DiffPath] = []
    backed_up: list[DiffPath] = []
    conflicts: list[ConflictIn] = []

    @model_validator(mode="after")
    def _conflict_names_paths(self) -> Self:
        if self.outcome == "conflict" and not self.conflicts:
            raise ValueError("a conflict outcome lists its conflicts")
        return self


class LeaseIn(StrictModel):
    lease_id: LeaseId


class CheckpointFailIn(StrictModel):
    lease_id: LeaseId
    reason: Reason


Seq = Annotated[int, Path(ge=1, le=MAX_INT)]
BranchKey = Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")]
Timestamp = Annotated[StrictInt, Field(ge=0, le=MAX_INT)]


class BranchIn(StrictModel):
    profile_id: Annotated[str, Field(pattern=r"^sbxprof_[0-9a-f]{32}$")] | None = None
    profile_name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]
    image_id: ImageId
    image_digest: Digest
    recipe_digest: Digest | None = None
    status: sandboxes.BranchStatus
    size_bytes: Annotated[StrictInt, Field(ge=0, le=2**63 - 1)] | None = None
    exit_code: Annotated[StrictInt, Field(ge=-255, le=255)] | None = None
    log_tail: Annotated[str, Field(max_length=sandboxes.LOG_TAIL)] | None = None
    built_at: Timestamp | None = None
    used_at: Timestamp | None = None


class EventsIn(StrictModel):
    events: Annotated[list[dict[str, Any]], Field(min_length=1, max_length=1000)]


class EventsOut(BaseModel):
    accepted: int
    refused: list[str]


class ConsoleOut(BaseModel):
    offset: int
    cols: int | None = None
    rows: int | None = None


class TokenOut(BaseModel):
    value: str
    expires_at: int

    @classmethod
    def of(cls, token: IssuedToken) -> Self:
        return cls(value=token.value, expires_at=token.expires_at)


class CredentialOut(BaseModel):
    value: str
    expires_at: int


class LeaseOut(BaseModel):
    id: str
    expires_at: int
    ttl_seconds: int

    @classmethod
    def of(cls, lease: Lease, now: int) -> Self:
        return cls(id=lease.id, expires_at=lease.expires_at, ttl_seconds=lease.expires_at - now)


class RegisterOut(BaseModel):
    runner_id: str
    token: TokenOut
    lease: LeaseOut


class DirectConsoleOut(BaseModel):
    port: int


class HeartbeatOut(BaseModel):
    lease: LeaseOut
    token: TokenOut | None
    # Present while the runner is to listen for naos-cli's direct attach.
    direct_console: DirectConsoleOut | None = None


def _small(data: dict[str, Any] | None) -> dict[str, Any] | None:
    if data is not None and len(json.dumps(data)) > a2a_runs.MAX_TEXT:
        raise ValueError(f"data is over {a2a_runs.MAX_TEXT} bytes")
    return data


TaskText = Annotated[str, Field(max_length=a2a_runs.MAX_TEXT)]
TaskData = Annotated[dict[str, Any] | None, AfterValidator(_small)]


class A2aTaskIn(StrictModel):
    peer: PeerName
    text: TaskText
    data: TaskData = None


class A2aReportIn(StrictModel):
    state: Literal["working", "completed", "failed", "canceled"]
    output: TaskText | None = None
    output_data: TaskData = None
    error: Annotated[str, Field(max_length=a2a_runs.MAX_ERROR)] | None = None


class A2aTaskOut(BaseModel):
    id: str
    peer: str
    served: str
    state: str
    output: str | None
    output_data: dict[str, Any] | None
    error: str | None
    created_at: int
    ended_at: int | None

    @classmethod
    def of(cls, task: A2aRunTask) -> Self:
        return cls.model_validate(task, from_attributes=True)


class DesiredRunOut(BaseModel):
    id: str
    status: RunStatus
    spec: RunSpec
    image_url: str
    console: Console
    policies: dict[PolicyKind, dict[str, Any] | None]
    credentials: dict[str, CredentialOut]
    secrets: dict[str, CredentialOut]
    mounts: dict[str, str]
    merge: dict[str, Any] | None
    checkpoint: dict[str, Any] | None = None
    # What the agent asked for and how it was answered, for its grants__list.
    grants: list[dict[str, Any]] = []
    suspended: bool = False
    # The sandbox the Run's a2a policy lets it start, as the Run took it.
    sandbox: dict[str, Any] | None = None
    # The browser the Run's browser policy lets it start, as the Run took it.
    browser: dict[str, Any] | None = None
    # The tasks other Runs handed to the agent this Run serves, open ones only.
    a2a_tasks: list[dict[str, Any]] = []


class DesiredStateOut(BaseModel):
    lease_id: str
    runs: list[DesiredRunOut]
    # The runner drops every cached image whose digest is not here, and every branch not named.
    images: list[str]
    branches: list[str] = []


def _issued(issued: dict[str, IssuedCredential]) -> dict[str, CredentialOut]:
    return {
        name: CredentialOut(value=item.value, expires_at=item.expires_at)
        for name, item in issued.items()
    }


GRANTS = frozenset({"grant_requested", "grant_used"})

router = APIRouter(prefix="/runners")


@router.post("/register", status_code=201, dependencies=[Depends(require_enrollment)])
def register(
    body: RegisterIn,
    request: Request,
    session: SessionDep,
    token_ttl: TokenTtlDep,
    lease_ttl: LeaseTtlDep,
    now: NowDep,
) -> RegisterOut:
    placement = body.placement.placement() if body.placement else None
    runner, token, lease = runners.register_runner(
        session, body.name, now, token_ttl, lease_ttl, placement, _address(request)
    )
    return RegisterOut(runner_id=runner.id, token=TokenOut.of(token), lease=LeaseOut.of(lease, now))


@router.post("/{runner_id}/heartbeat")
def heartbeat(
    body: HeartbeatIn,
    request: Request,
    principal: PrincipalDep,
    session: SessionDep,
    lease_ttl: LeaseTtlDep,
    token_ttl: TokenTtlDep,
    now: NowDep,
) -> HeartbeatOut:
    beat = runners.heartbeat(
        session,
        principal,
        body.capacity,
        now,
        lease_ttl,
        token_ttl,
        interval=body.interval_seconds,
        placement=body.placement.placement() if body.placement else None,
        address=_address(request),
    )
    if body.direct_console is not None:
        direct_consoles.reported(session, principal.runner_id, body.direct_console.fingerprint, now)
        session.commit()
    port = direct_consoles.port_of(session, principal.runner_id)
    return HeartbeatOut(
        lease=LeaseOut.of(beat.lease, now),
        token=TokenOut.of(beat.token) if beat.token else None,
        direct_console=DirectConsoleOut(port=port) if port is not None else None,
    )


@router.get("/{runner_id}/runs")
def desired_runs(
    principal: PrincipalDep, session: SessionDep, now: NowDep, credential_ttl: CredentialTtlDep
) -> DesiredStateOut:
    lease_id, desired = runners.desired_state(session, principal.runner_id, now, credential_ttl)
    return DesiredStateOut(
        lease_id=lease_id,
        runs=[
            DesiredRunOut(
                id=item.run.id,
                status=item.run.status,
                spec=RunSpec.model_validate(item.run.spec),
                image_url=item.image_url,
                console=item.console,
                policies=item.policies,
                credentials=_issued(item.credentials),
                secrets=_issued(item.secrets),
                mounts=item.mounts,
                merge=item.merge,
                checkpoint=item.checkpoint,
                grants=item.grants,
                suspended=item.suspended,
                sandbox=item.sandbox,
                browser=item.browser,
                a2a_tasks=item.a2a_tasks,
            )
            for item in desired
        ],
        images=runners.listed_images(session),
        branches=runners.kept_branches(session, principal.runner_id, desired),
    )


@router.post("/{runner_id}/runs/{run_id}/transition")
def transition(
    run_id: str, body: TransitionIn, principal: PrincipalDep, session: SessionDep, now: NowDep
) -> RunRead:
    run = runners.transition(
        session,
        principal.runner_id,
        run_id,
        body.lease_id,
        body.expected,
        body.target,
        body.reason,
        now,
    )
    return RunRead.of(run)


@router.post("/{runner_id}/runs/{run_id}/diff")
def report_diff(
    run_id: str, body: DiffIn, principal: PrincipalDep, session: SessionDep, now: NowDep
) -> RunRead:
    entries = [
        entry.model_dump(mode="json", by_alias=True, exclude_none=True) for entry in body.entries
    ]
    run = merges.report_diff(session, principal.runner_id, run_id, body.lease_id, entries, now)
    return RunRead.of(run)


@router.post("/{runner_id}/runs/{run_id}/merge")
def report_merge(
    run_id: str, body: MergeResultIn, principal: PrincipalDep, session: SessionDep, now: NowDep
) -> RunRead:
    applied = body.outcome == "applied"
    report = body.model_dump(include={"applied", "skipped", "exported", "backed_up"})
    conflicts = [conflict.model_dump() for conflict in body.conflicts]
    run = merges.report_merge(
        session,
        principal.runner_id,
        run_id,
        body.lease_id,
        report if applied else None,
        None if applied else conflicts,
        now,
    )
    return RunRead.of(run)


def _merge_result(body: MergeResultIn) -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None]:
    if body.outcome == "applied":
        return body.model_dump(include={"applied", "skipped", "exported", "backed_up"}), None
    return None, [conflict.model_dump() for conflict in body.conflicts]


@router.post("/{runner_id}/runs/{run_id}/checkpoints/{seq}/collecting")
def checkpoint_collecting(
    run_id: str, seq: Seq, body: LeaseIn, principal: PrincipalDep, session: SessionDep, now: NowDep
) -> CheckpointSummary:
    checkpoint = checkpoints.collecting(
        session, principal.runner_id, run_id, seq, body.lease_id, now
    )
    return CheckpointSummary.of(checkpoint)


@router.post("/{runner_id}/runs/{run_id}/checkpoints/{seq}/diff")
def checkpoint_diff(
    run_id: str, seq: Seq, body: DiffIn, principal: PrincipalDep, session: SessionDep, now: NowDep
) -> CheckpointSummary:
    entries = [
        entry.model_dump(mode="json", by_alias=True, exclude_none=True) for entry in body.entries
    ]
    checkpoint = checkpoints.report_diff(
        session, principal.runner_id, run_id, seq, body.lease_id, entries, now
    )
    return CheckpointSummary.of(checkpoint)


@router.post("/{runner_id}/runs/{run_id}/checkpoints/{seq}/merge")
def checkpoint_merge(
    run_id: str,
    seq: Seq,
    body: MergeResultIn,
    principal: PrincipalDep,
    session: SessionDep,
    now: NowDep,
) -> CheckpointSummary:
    report, conflicts = _merge_result(body)
    checkpoint = checkpoints.report_merge(
        session, principal.runner_id, run_id, seq, body.lease_id, report, conflicts, now
    )
    return CheckpointSummary.of(checkpoint)


@router.post("/{runner_id}/runs/{run_id}/checkpoints/{seq}/fail")
def checkpoint_fail(
    run_id: str,
    seq: Seq,
    body: CheckpointFailIn,
    principal: PrincipalDep,
    session: SessionDep,
    now: NowDep,
) -> CheckpointSummary:
    checkpoint = checkpoints.fail(
        session, principal.runner_id, run_id, seq, body.lease_id, body.reason, now
    )
    return CheckpointSummary.of(checkpoint)


@router.post("/{runner_id}/events")
def report_events(
    body: EventsIn, principal: PrincipalDep, session: SessionDep, now: NowDep
) -> EventsOut:
    events, invalid = audit.parse_events(body.events)
    asked = [(event.id, event.event, event.fields) for event in events if event.event in GRANTS]
    accepted, refused = audit.ingest(session, principal.runner_id, events, now, invalid)
    for event_id, name, fields in asked:
        if event_id in refused:
            continue
        if name == "grant_requested":
            grants.request(session, fields["run_id"], fields["grant_id"], fields, now)
        else:
            grants.used(session, fields["run_id"], fields["grant_id"], now)
    return EventsOut(accepted=accepted, refused=refused)


@router.post("/{runner_id}/runs/{run_id}/console", response_model_exclude_none=True)
def report_console(
    request: Request,
    run_id: str,
    offset: Annotated[int, Query(ge=0, le=MAX_INT)],
    principal: PrincipalDep,
    session: SessionDep,
    limit: ConsoleLimitDep,
    now: NowDep,
    # A quiet run ships an empty body once a tick to collect the size.
    data: Annotated[bytes, Body(media_type="application/octet-stream")] = b"",
) -> ConsoleOut:
    start, fresh = consoles.append(session, principal.runner_id, run_id, offset, data, limit, now)
    held = start + len(fresh)
    if fresh:
        request.app.state.console_hub.publish(run_id, start, fresh)
    wanted = consoles.size(session, run_id)
    if wanted is None:
        return ConsoleOut(offset=held)
    return ConsoleOut(offset=held, cols=wanted.cols, rows=wanted.rows)


TaskId = Annotated[str, Path(pattern=r"^a2atask_[0-9a-f]{32}$")]


# The agent of this Run hands a task to the agent another Run serves; its runner is woken.
@router.post("/{runner_id}/runs/{run_id}/a2a/tasks", status_code=201)
def send_a2a_task(
    request: Request,
    run_id: str,
    body: A2aTaskIn,
    principal: PrincipalDep,
    session: SessionDep,
    now: NowDep,
) -> A2aTaskOut:
    task = a2a_runs.send(session, principal.runner_id, run_id, body.peer, body.text, body.data, now)
    request.app.state.wake_hub.wake_all()
    return A2aTaskOut.of(task)


@router.get("/{runner_id}/runs/{run_id}/a2a/tasks/{task_id}")
def read_a2a_task(
    run_id: str, task_id: TaskId, principal: PrincipalDep, session: SessionDep, now: NowDep
) -> A2aTaskOut:
    return A2aTaskOut.of(a2a_runs.read(session, principal.runner_id, run_id, task_id, now))


@router.post("/{runner_id}/runs/{run_id}/a2a/tasks/{task_id}/cancel")
def cancel_a2a_task(
    request: Request,
    run_id: str,
    task_id: TaskId,
    principal: PrincipalDep,
    session: SessionDep,
    now: NowDep,
) -> A2aTaskOut:
    task = a2a_runs.cancel(session, principal.runner_id, run_id, task_id, now)
    request.app.state.wake_hub.wake_all()
    return A2aTaskOut.of(task)


# The runner of a serving Run says where a task it was handed stands.
@router.put("/{runner_id}/runs/{run_id}/a2a/served/{task_id}")
def report_a2a_task(
    run_id: str,
    task_id: TaskId,
    body: A2aReportIn,
    principal: PrincipalDep,
    session: SessionDep,
    now: NowDep,
) -> A2aTaskOut:
    fields = body.model_dump(exclude={"state"})
    task = a2a_runs.report(session, principal.runner_id, run_id, task_id, body.state, fields, now)
    return A2aTaskOut.of(task)


@router.put("/{runner_id}/branches/{key}", status_code=204)
def report_branch(
    key: BranchKey, body: BranchIn, principal: PrincipalDep, session: SessionDep
) -> None:
    sandboxes.report_branch(
        session,
        principal.runner_id,
        key,
        sandboxes.BranchReport(**body.model_dump()),
    )
