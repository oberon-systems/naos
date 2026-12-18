from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from uuid import uuid4

from sqlmodel import Session, col, delete, func, or_, select, update

from naos_api import a2a_agents, a2a_runs, audit, browser, mcp_servers, sandboxes
from naos_api.a2a import A2aPolicyIn, resolve_a2a_policy, sandbox_names
from naos_api.audit import Actor
from naos_api.clock import now_ts
from naos_api.errors import (
    CredentialGrantError,
    IdempotencyConflictError,
    InvalidTransitionError,
    NotFoundError,
    PolicyError,
    SubscriptionHarnessError,
    SubscriptionMountError,
)
from naos_api.images.agents import AGENT
from naos_api.images.service import booted_image, check_agent, check_image, check_tagged
from naos_api.lifecycle import (
    ACTIVE,
    CHECKPOINT_OPEN,
    TERMINAL,
    CheckpointStatus,
    RunStatus,
    ensure_transition,
)
from naos_api.mcp import McpPolicyIn, resolve_mcp_policy
from naos_api.model import ModelPolicyIn, resolve_model_policy
from naos_api.models import (
    A2aRunTask,
    ConsoleChunk,
    ConsoleSize,
    ConsoleTicket,
    Lease,
    Merge,
    Policy,
    Profile,
    Run,
    RunA2a,
    RunBrowser,
    RunCheckpoint,
    RunGrant,
    Runner,
    RunPolicy,
    RunSandbox,
    RunSuspension,
)
from naos_api.network import NetworkPolicyIn, resolve_network_policy
from naos_api.policies import (
    check_refs,
    create_a2a_policy,
    create_mcp_policy,
    create_model_policy,
    create_network_policy,
    create_shell_policy,
    held_document,
    names_policy,
)
from naos_api.secrets import mounts_of
from naos_api.shell import ShellPolicyIn, resolve_shell_policy
from naos_api.spec import DEFAULT_HARNESS, PolicyKind, RunSpec, digest_of

MAX_REASON_LENGTH = 500
CREATE_ATTEMPTS = 3
DAY = 86400

RunState = str
# The states an operator filters by, disjoint by construction: a run waiting for a
# merge decision is no longer running, even though ACTIVE still counts its slot.
STATES: dict[RunState, frozenset[RunStatus]] = {
    "active": frozenset(ACTIVE) - {RunStatus.WAITING_MERGE},
    "queued": frozenset({RunStatus.PENDING}),
    "waiting_merge": frozenset({RunStatus.WAITING_MERGE}),
    "failed": frozenset({RunStatus.FAILED}),
}

Edited = McpPolicyIn | NetworkPolicyIn | ShellPolicyIn | ModelPolicyIn | A2aPolicyIn

_STOP_TARGETS = {
    RunStatus.PENDING: RunStatus.CANCELLED,
    RunStatus.STARTING: RunStatus.STOPPING,
    RunStatus.STARTED: RunStatus.STOPPING,
}


def _by_key(session: Session, idempotency_key: str) -> Run | None:
    return session.exec(select(Run).where(Run.idempotency_key == idempotency_key)).first()


def _replay(run: Run, request_digest: str) -> Run:
    if run.request_digest != request_digest:
        raise IdempotencyConflictError("Idempotency-Key was already used with a different spec")
    return run


def _check_runner(session: Session, runner_id: str | None) -> None:
    if runner_id is None:
        return
    runner = session.get(Runner, runner_id)
    if runner is None or runner.revoked_at is not None:
        raise PolicyError(
            f"runner {runner_id} does not exist or is revoked", code="runner_unavailable"
        )
    if runner.drained_at is not None:
        raise PolicyError(f"runner {runner_id} is draining", code="runner_draining")


def _workspace(session: Session, policy_id: str | None) -> str | None:
    policy = session.get(Policy, policy_id) if policy_id else None
    return PurePosixPath(policy.document["workdir"]).name if policy else None


def _free_slots(session: Session, pinned: str | None, now: int) -> int:
    statement = (
        select(Lease.id, Runner.capacity)
        .join(Runner, col(Runner.id) == col(Lease.runner_id))
        .where(
            col(Lease.expired_at).is_(None),
            col(Lease.expires_at) > now,
            col(Runner.revoked_at).is_(None),
            col(Runner.drained_at).is_(None),
        )
    )
    if pinned is not None:
        statement = statement.where(col(Lease.runner_id) == pinned)
    free = 0
    for lease_id, capacity in session.exec(statement).all():
        held = session.exec(
            select(func.count())
            .select_from(Run)
            .where(col(Run.lease_id) == lease_id, col(Run.status).not_in(TERMINAL))
        ).one()
        free += max((capacity or 0) - held, 0)
    return free


def _waiting(session: Session, pinned: str | None) -> int:
    statement = (
        select(func.count())
        .select_from(Run)
        .where(col(Run.status) == RunStatus.PENDING, col(Run.lease_id).is_(None))
    )
    if pinned is not None:
        statement = statement.where(or_(col(Run.runner_id).is_(None), col(Run.runner_id) == pinned))
    return int(session.exec(statement).one())


def credential_names(
    mcp: dict[str, Any] | None, model: dict[str, Any] | None, a2a: dict[str, Any] | None = None
) -> set[str]:
    names = {
        server["credential"] for server in (mcp or {}).get("servers", []) if server["credential"]
    }
    names |= a2a_agents.credential_names(a2a)
    return names | {provider["credential"] for provider in (model or {}).get("providers", [])}


def subscription_names(model: dict[str, Any] | None) -> set[str]:
    """The token of a subscription is the agent's as well: Claude Code logs in with it."""
    providers = (model or {}).get("providers", [])
    return {provider["credential"] for provider in providers if provider.get("subscription")}


def check_grants(
    mcp: dict[str, Any] | None,
    model: dict[str, Any] | None,
    harness: str | None,
    a2a: dict[str, Any] | None = None,
) -> None:
    """A secret naos uses itself is never also handed to the agent, but for a subscription,
    whose token the agent holds through its secret's mount rather than an mcp grant."""
    granted = set((mcp or {}).get("secrets", []))
    subscriptions = subscription_names(model)
    shared = sorted(granted & (credential_names(mcp, model, a2a) - subscriptions))
    if shared:
        raise CredentialGrantError(f"the mcp policy grants {shared[0]}, a credential naos uses")
    if subscriptions and harness != "claude":
        raise SubscriptionHarnessError("only the claude harness can use a claude subscription")


def _sandbox(session: Session, policy_id: str | None) -> dict[str, Any] | None:
    """What a Run's a2a policy lets it start: the sandbox profiles it names, as they stand now."""
    policy = session.get(Policy, policy_id) if policy_id else None
    if policy is None:
        return None
    for name in sandbox_names(policy.document):
        profile = sandboxes.profile_by_name(session, name, lock=True)
        if profile is None:
            raise PolicyError(
                f"the a2a policy names sandbox profile {name}, which does not exist",
                code="sandbox_profile_not_found",
            )
        taken = sandboxes.snapshot(session, profile)
        return {
            "policy_id": policy.id,
            "profile_id": profile.id,
            "image_id": taken["image"]["id"],
            "branch_key": taken["branch_key"],
            "document": {"a2a": policy.document, "sandbox": taken},
        }
    return None


def create_run(
    session: Session,
    spec: RunSpec,
    idempotency_key: str,
    profile_id: str | None = None,
    now: int | None = None,
) -> tuple[Run, bool]:
    document = spec.model_dump(mode="json")
    request_digest = digest_of({"spec": document, "profile_id": profile_id})
    existing = _by_key(session, idempotency_key)
    if existing is not None:
        return _replay(existing, request_digest), False

    if spec.model.policy is None:
        raise PolicyError("a run needs a model policy", code="model_policy_missing")
    check_refs(session, spec)
    check_image(session, spec.image)
    check_tagged(session, spec.image.id, AGENT, "run_image_not_agent")
    _check_runner(session, spec.runner)
    refs = spec.policy_refs()
    mcp = session.get(Policy, refs[PolicyKind.MCP]) if refs[PolicyKind.MCP] else None
    mcp_document = mcp_servers.snapshot(session, mcp.document) if mcp else None
    model = session.get(Policy, refs[PolicyKind.MODEL])
    a2a = session.get(Policy, refs[PolicyKind.A2A]) if refs[PolicyKind.A2A] else None
    a2a_document = a2a_agents.snapshot(session, a2a.document) if a2a else None
    check_grants(mcp_document, model.document if model else None, spec.harness, a2a_document)
    check_agent(session, spec.image.id, spec.harness, model.document if model else None)
    subscriptions = subscription_names(model.document if model else None)
    if unmounted := sorted(subscriptions - set(mounts_of(session, subscriptions))):
        raise SubscriptionMountError(f"the secret {unmounted[0]} of the subscription has no mount")
    sandbox = _sandbox(session, refs[PolicyKind.A2A])
    browsing = session.get(Policy, refs[PolicyKind.BROWSER]) if refs[PolicyKind.BROWSER] else None
    taken = browser.snapshot(session, browsing) if browsing else None
    profile = session.get(Profile, profile_id) if profile_id else None
    created = {
        "workspace": _workspace(session, refs[PolicyKind.MOUNT]),
        "profile": profile.name if profile else None,
    }
    for attempt in range(CREATE_ATTEMPTS):
        run = Run(
            id=f"run_{uuid4().hex}",
            seq=session.exec(select(func.coalesce(func.max(Run.seq), 0))).one() + 1,
            spec=document,
            mount_policy_id=refs[PolicyKind.MOUNT],
            network_policy_id=refs[PolicyKind.NETWORK],
            shell_policy_id=refs[PolicyKind.SHELL],
            mcp_policy_id=refs[PolicyKind.MCP],
            mcp_document=mcp_document,
            model_policy_id=refs[PolicyKind.MODEL],
            profile_id=profile_id,
            runner_id=spec.runner,
            idempotency_key=idempotency_key,
            request_digest=request_digest,
        )
        position = _waiting(session, spec.runner) + 1
        queued = _free_slots(session, spec.runner, now or now_ts()) < position
        session.add(run)
        if sandbox is not None:
            session.add(RunSandbox(run_id=run.id, **sandbox))
        if a2a is not None and a2a_document is not None:
            session.add(RunA2a(run_id=run.id, policy_id=a2a.id, document=a2a_document))
        if browsing is not None and taken is not None:
            image_id = taken["image"]["id"]
            session.add(
                RunBrowser(run_id=run.id, policy_id=browsing.id, image_id=image_id, document=taken)
            )
        audit.record(session, "run_created", actor="operator", run_id=run.id, **created)
        if queued:
            audit.record(session, "run_queued", actor="operator", run_id=run.id, position=position)
        try:
            session.commit()
        except Exception:
            session.rollback()
            existing = _by_key(session, idempotency_key)
            if existing is not None:
                return _replay(existing, request_digest), False
            if attempt == CREATE_ATTEMPTS - 1:
                raise
            continue
        return run, True
    raise AssertionError("unreachable")


def get_run(session: Session, run_id: str) -> Run:
    run = session.get(Run, run_id)
    if run is None:
        raise NotFoundError(f"run {run_id} does not exist", code="run_not_found")
    return run


def list_runs(
    session: Session,
    status: RunStatus | None = None,
    state: RunState | None = None,
    limit: int = 50,
    offset: int = 0,
    runner: str | None = None,
    image: str | None = None,
    profile: str | None = None,
    policy: str | None = None,
) -> Sequence[Run]:
    statement = select(Run)
    if status is not None:
        statement = statement.where(Run.status == status)
    if state is not None:
        statement = statement.where(col(Run.status).in_(STATES[state]))
    if runner is not None:
        leases = select(Lease.id).where(col(Lease.runner_id) == runner)
        statement = statement.where(col(Run.lease_id).in_(leases))
    if image is not None:
        statement = statement.where(booted_image() == image)
    if profile is not None:
        statement = statement.where(col(Run.profile_id) == profile)
    if policy is not None:
        statement = statement.where(names_policy(policy))
    statement = statement.order_by(col(Run.seq).desc()).offset(offset).limit(limit)
    return session.exec(statement).all()


@dataclass(frozen=True)
class RunView:
    run: Run
    runner: Runner | None
    workspace: str | None
    changed: int | None
    conflicts: int | None


def _runners_of(session: Session, runs: Sequence[Run]) -> dict[str, Runner]:
    leases = {run.lease_id for run in runs if run.lease_id}
    if not leases:
        return {}
    pairs = session.exec(
        select(Lease.id, Runner)
        .join(Runner, col(Runner.id) == col(Lease.runner_id))
        .where(col(Lease.id).in_(leases))
    ).all()
    return {lease_id: runner for lease_id, runner in pairs}


def _workspaces_of(session: Session, runs: Sequence[Run]) -> dict[str, str]:
    policies = {run.mount_policy_id for run in runs if run.mount_policy_id}
    if not policies:
        return {}
    rows = session.exec(
        select(Policy.id, Policy.document).where(col(Policy.id).in_(policies))
    ).all()
    return {policy_id: PurePosixPath(document["workdir"]).name for policy_id, document in rows}


def _entries(entries: Sequence[dict[str, Any]]) -> int:
    return sum(1 for entry in entries if entry["change"] != "rejected")


def _merges_of(session: Session, runs: Sequence[Run]) -> dict[str, tuple[int, int]]:
    ids = [run.id for run in runs]
    if not ids:
        return {}
    rows = session.exec(
        select(Merge.run_id, Merge.entries, Merge.conflicts).where(col(Merge.run_id).in_(ids))
    ).all()
    return {
        run_id: (_entries(entries), len(conflicts or [])) for run_id, entries, conflicts in rows
    }


def view_runs(session: Session, runs: Sequence[Run]) -> list[RunView]:
    """Decorate a page of runs with what the operator sees beside them.

    Three queries for the whole page, so a longer list costs no more round trips.
    """
    runners = _runners_of(session, runs)
    workspaces = _workspaces_of(session, runs)
    merges = _merges_of(session, runs)
    views: list[RunView] = []
    for run in runs:
        changed, conflicts = merges.get(run.id, (None, None))
        views.append(
            RunView(
                run=run,
                runner=runners.get(run.lease_id) if run.lease_id else None,
                workspace=workspaces.get(run.mount_policy_id) if run.mount_policy_id else None,
                changed=changed,
                conflicts=conflicts,
            )
        )
    return views


@dataclass(frozen=True)
class RunSummary:
    counts: dict[RunStatus, int]
    open: int
    oldest_pending_at: int | None
    failed_24h: int
    last_failure_reason: str | None


def summary(session: Session) -> RunSummary:
    """The fleet at a glance. Reads the row clock, the one that wrote finished_at."""
    now = now_ts()
    counts = {
        RunStatus(status): int(count)
        for status, count in session.exec(
            select(Run.status, func.count()).group_by(col(Run.status))
        ).all()
    }
    oldest = session.exec(
        select(func.min(Run.created_at)).where(col(Run.status) == RunStatus.PENDING)
    ).one()
    since = now - DAY
    failed = (col(Run.status) == RunStatus.FAILED, col(Run.finished_at) >= since)
    failed_24h = int(session.exec(select(func.count()).select_from(Run).where(*failed)).one())
    reason = session.exec(
        select(Run.status_reason).where(*failed).order_by(col(Run.finished_at).desc()).limit(1)
    ).first()
    return RunSummary(
        counts=counts,
        open=sum(count for status, count in counts.items() if status not in TERMINAL),
        oldest_pending_at=oldest,
        failed_24h=failed_24h,
        last_failure_reason=reason,
    )


def stamps(target: RunStatus, now: int) -> dict[str, int]:
    """When a run started and when it stopped, so a duration is never the queue time."""
    if target is RunStatus.STARTING:
        return {"started_at": now}
    return {"finished_at": now} if target in TERMINAL else {}


def transition_run(
    session: Session,
    run_id: str,
    expected: RunStatus,
    target: RunStatus,
    reason: str | None = None,
    *,
    lease_id: str | None = None,
    actor: Actor = "operator",
    runner_id: str | None = None,
) -> Run:
    ensure_transition(expected, target)
    if target is RunStatus.FAILED and not (reason and len(reason) <= MAX_REASON_LENGTH):
        raise ValueError(f"FAILED requires a reason of 1..{MAX_REASON_LENGTH} characters")

    now = now_ts()
    statement = update(Run).where(col(Run.id) == run_id, col(Run.status) == expected)
    if lease_id is not None:
        live = select(Lease.id).where(col(Lease.id) == lease_id, col(Lease.expired_at).is_(None))
        statement = statement.where(col(Run.lease_id) == lease_id, live.exists())
    statement = statement.values(
        status=target, status_reason=reason, updated_at=now, **stamps(target, now)
    )
    result = session.exec(statement)
    if result.rowcount == 1:
        audit.transitioned(
            session, run_id, expected, target, reason, actor=actor, runner_id=runner_id
        )
        if expected is RunStatus.STARTED or target in TERMINAL:
            cancel_checkpoints(session, run_id, now, target in TERMINAL, actor, runner_id)
        if expected is RunStatus.STARTED:
            session.exec(delete(RunSuspension).where(col(RunSuspension.run_id) == run_id))
    session.commit()

    run = get_run(session, run_id)
    if result.rowcount == 1 or run.status is target:
        return run
    raise InvalidTransitionError(f"run {run_id} is {run.status}, expected {expected}")


# A checkpoint whose decision is on its way to the host outlives the stop; the end of the Run
# ends it too. What it left on the host, the final collection sees as unchanged.
def cancel_checkpoints(
    session: Session,
    run_id: str,
    now: int,
    decided_too: bool,
    actor: Actor,
    runner_id: str | None,
) -> None:
    statement = select(RunCheckpoint).where(
        col(RunCheckpoint.run_id) == run_id, col(RunCheckpoint.status).in_(CHECKPOINT_OPEN)
    )
    for checkpoint in session.exec(statement).all():
        if checkpoint.decision is not None and not decided_too:
            continue
        seq, was = checkpoint.seq, checkpoint.status
        cancelled = session.exec(
            update(RunCheckpoint)
            .where(
                col(RunCheckpoint.run_id) == run_id,
                col(RunCheckpoint.seq) == seq,
                col(RunCheckpoint.status) == was,
            )
            .values(status=CheckpointStatus.CANCELLED, updated_at=now)
        )
        if cancelled.rowcount == 1:
            audit.record(
                session,
                "checkpoint_cancelled",
                actor=actor,
                run_id=run_id,
                runner_id=runner_id,
                seq=seq,
                status=was,
            )


# Every table naming a Run, cleared when the Run is deleted; the audit trail is history and stays.
RUN_DEPENDENTS = (
    RunPolicy,
    RunSandbox,
    RunA2a,
    A2aRunTask,
    RunBrowser,
    Merge,
    RunCheckpoint,
    RunGrant,
    RunSuspension,
    ConsoleChunk,
    ConsoleSize,
    ConsoleTicket,
)


# A finished Run goes with its console, merge and policy edits; the audit trail stays.
def delete_run(session: Session, run_id: str) -> None:
    run = get_run(session, run_id)
    if run.status not in TERMINAL:
        raise InvalidTransitionError(
            f"run #{run.seq} is {run.status}: stop it before deleting", code="run_not_stopped"
        )
    for table in RUN_DEPENDENTS:
        session.exec(delete(table).where(col(table.run_id) == run_id))
    a2a_runs.delete_served(session, run_id)
    session.exec(delete(Run).where(col(Run.id) == run_id))
    audit.record(
        session, "run_deleted", actor="operator", run_id=run_id, seq=run.seq, status=str(run.status)
    )
    session.commit()


def stop_run(session: Session, run_id: str) -> Run:
    status = get_run(session, run_id).status
    audit.record(session, "run_stop_requested", actor="operator", run_id=run_id, status=str(status))
    session.commit()
    # The lifecycle is acyclic, so racing a runner can move the run at most len(RunStatus) times.
    for _ in RunStatus:
        run = get_run(session, run_id)
        current = run.status
        target = _STOP_TARGETS.get(current)
        if target is None:
            return run
        try:
            return transition_run(session, run_id, current, target)
        except InvalidTransitionError:
            continue
    raise InvalidTransitionError(
        f"run {run_id} kept changing while being stopped", code="run_kept_changing"
    )


def policy_history(session: Session, run_id: str) -> Sequence[RunPolicy]:
    statement = select(RunPolicy).where(col(RunPolicy.run_id) == run_id)
    return session.exec(statement.order_by(col(RunPolicy.seq))).all()


def _stored(session: Session, kind: PolicyKind, policy_id: str) -> dict[str, Any]:
    policy = session.get(Policy, policy_id)
    if policy is None or policy.kind != kind:
        raise PolicyError(f"{kind} policy {policy_id} does not exist", code="policy_not_found")
    return policy.document


def _edited(kind: PolicyKind, edited: Edited) -> dict[str, Any]:
    if kind is PolicyKind.MCP and isinstance(edited, McpPolicyIn):
        return resolve_mcp_policy(edited).model_dump(mode="json")
    if kind is PolicyKind.NETWORK and isinstance(edited, NetworkPolicyIn):
        return resolve_network_policy(edited).model_dump(mode="json")
    if kind is PolicyKind.SHELL and isinstance(edited, ShellPolicyIn):
        return resolve_shell_policy(edited).model_dump(mode="json")
    if kind is PolicyKind.MODEL and isinstance(edited, ModelPolicyIn):
        return resolve_model_policy(edited).model_dump(mode="json")
    if kind is PolicyKind.A2A and isinstance(edited, A2aPolicyIn):
        return resolve_a2a_policy(edited).document()
    raise PolicyError(f"the document is not a {kind} policy", code="policy_kind_mismatch")


def _saved(session: Session, edited: Edited, name: str | None) -> str:
    if isinstance(edited, McpPolicyIn):
        return create_mcp_policy(session, edited, name)[0].id
    if isinstance(edited, NetworkPolicyIn):
        return create_network_policy(session, edited, name)[0].id
    if isinstance(edited, ModelPolicyIn):
        return create_model_policy(session, edited, name)[0].id
    if isinstance(edited, A2aPolicyIn):
        return create_a2a_policy(session, edited, name)[0].id
    return create_shell_policy(session, edited, name)[0].id


def change_policy(
    session: Session,
    run_id: str,
    kind: PolicyKind,
    policy_id: str | None,
    edited: Edited | None = None,
    save_as: str | None = None,
    *,
    save: bool = False,
) -> Run:
    """Gives a STARTED Run a stored policy or an edited document.

    The document belongs to this Run alone unless `save` stores it as a policy first.
    """
    run = get_run(session, run_id)
    if kind is PolicyKind.MOUNT:
        raise PolicyError("the mount policy of a run cannot change", code="mount_policy_fixed")
    if kind is PolicyKind.BROWSER:
        raise PolicyError("the browser policy of a run cannot change", code="browser_policy_fixed")
    if edited is not None:
        rules = _edited(kind, edited)
    elif policy_id is not None:
        rules = _stored(session, kind, policy_id)
    else:
        raise PolicyError(
            "a change names a policy or carries a document", code="policy_change_ambiguous"
        )
    stale = InvalidTransitionError(f"run {run_id} is {run.status}, expected STARTED")
    if run.status is not RunStatus.STARTED:
        raise stale
    harness = run.spec.get("harness", DEFAULT_HARNESS)
    # Only the mcp document is kept on the Run; any other kind is read back from its history.
    values: dict[str, Any] = {f"{kind}_policy_id": policy_id}
    model = held_document(session, run, PolicyKind.MODEL)
    a2a = session.get(RunA2a, run_id)
    if kind is PolicyKind.MCP:
        document = mcp_servers.snapshot(session, rules)
        current = run.mcp_document
        values["mcp_document"] = document
        check_grants(document, model, harness, a2a.document if a2a else None)
    elif kind is PolicyKind.A2A:
        # The Run has no a2a column: its document and policy live in run_a2a.
        document = a2a_agents.snapshot(session, rules)
        a2a_runs.check_accept(session, document)
        current = a2a.document if a2a else None
        values = {}
        check_grants(run.mcp_document, model, harness, document)
    else:
        document = rules
        current = held_document(session, run, kind)
        if kind is PolicyKind.MODEL:
            check_grants(run.mcp_document, document, harness, a2a.document if a2a else None)
            check_agent(session, run.spec["image"]["id"], harness, document)
    if kind is PolicyKind.A2A:
        previous = a2a.policy_id if a2a else None
    else:
        previous = getattr(run, f"{kind}_policy_id")
    if edited is not None and save:
        policy_id = _saved(session, edited, save_as)
        if kind is not PolicyKind.A2A:
            values[f"{kind}_policy_id"] = policy_id
    if previous == policy_id and current == document:
        return run
    result = session.exec(
        update(Run)
        .where(col(Run.id) == run_id, col(Run.status) == RunStatus.STARTED)
        .values(updated_at=now_ts(), **values)
    )
    if result.rowcount != 1:
        session.rollback()
        raise stale
    if kind is PolicyKind.A2A:
        held_a2a = a2a or RunA2a(run_id=run_id, policy_id=policy_id, document=document)
        held_a2a.policy_id, held_a2a.document = policy_id, document
        session.add(held_a2a)
    held = select(func.coalesce(func.max(RunPolicy.seq), 0)).where(col(RunPolicy.run_id) == run_id)
    session.add(
        RunPolicy(
            run_id=run_id,
            seq=session.exec(held).one() + 1,
            kind=kind,
            policy_id=policy_id,
            previous_id=previous,
            document=document,
        )
    )
    changed = {"kind": str(kind), "from": previous, "to": policy_id, "digest": digest_of(rules)}
    audit.record(session, "policy_changed", actor="operator", run_id=run_id, **changed)
    session.commit()
    return get_run(session, run_id)
