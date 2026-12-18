import re
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Self
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    create_model,
    model_validator,
)
from sqlmodel import Session, and_, col, func, or_, select

from naos_api.clock import now_ts
from naos_api.errors import NotFoundError
from naos_api.lifecycle import RunStatus
from naos_api.models import MAX_INT, AuditEvent, AuditEventUser, Lease, Run

Actor = Literal["operator", "runner", "system"]


@dataclass(frozen=True)
class Who:
    user_id: str
    name: str


# The user a request acts as, set by its authentication; every operator event names them.
acting: ContextVar[Who | None] = ContextVar("acting", default=None)
_EVENT_ID = re.compile(r"evt_[0-9a-f]{32}")
EventId = Annotated[str, Field(pattern=r"^evt_[0-9a-f]{32}$")]
Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9_]{1,64}$")]
Name = Annotated[str, Field(max_length=256)]
Text = Annotated[str, Field(max_length=500)]
GuestPath = Annotated[str, Field(max_length=4096)]
Count = Annotated[StrictInt, Field(ge=0, le=MAX_INT)]
McpRule = Annotated[str, Field(pattern=r"^(none|[0-9]{1,6})$")]

API_EVENTS: dict[str, frozenset[str]] = {
    "run_created": frozenset({"workspace", "profile"}),
    "run_queued": frozenset({"position"}),
    "run_assigned": frozenset({"lease_id", "slot", "slots"}),
    "run_transition": frozenset({"from", "to", "reason"}),
    "run_stop_requested": frozenset({"status"}),
    "run_suspended": frozenset(),
    "run_resumed": frozenset(),
    "run_deleted": frozenset({"seq", "status"}),
    "runner_registered": frozenset(),
    "runner_revoked": frozenset(),
    "runner_drained": frozenset(),
    "lease_acquired": frozenset({"lease_id"}),
    "lease_expired": frozenset({"lease_id"}),
    "token_rotated": frozenset(),
    "waiting_rebound": frozenset({"lease_id"}),
    "credentials_issued": frozenset({"names", "ttl"}),
    "diff_reported": frozenset({"entries", "rejected", "sensitive", "policy", "decided"}),
    "merge_decided": frozenset({"paths", "resolutions"}),
    "merge_reported": frozenset(
        {"outcome", "applied", "skipped", "exported", "backed_up", "conflicts"}
    ),
    "merge_content_viewed": frozenset({"path", "index"}),
    "checkpoint_requested": frozenset({"seq"}),
    "checkpoint_reported": frozenset(
        {"seq", "entries", "rejected", "sensitive", "skipped_before", "policy", "decided"}
    ),
    "checkpoint_decided": frozenset({"seq", "paths", "resolutions"}),
    "checkpoint_merged": frozenset(
        {"seq", "outcome", "applied", "skipped", "exported", "backed_up", "conflicts"}
    ),
    "checkpoint_rejected": frozenset({"seq"}),
    "checkpoint_cancelled": frozenset({"seq", "status"}),
    "checkpoint_failed": frozenset({"seq", "reason"}),
    "checkpoint_content_viewed": frozenset({"seq", "path", "index"}),
    "policy_created": frozenset({"policy_id", "kind"}),
    "policy_named": frozenset({"policy_id", "kind", "name"}),
    "policy_deleted": frozenset({"policy_id", "kind", "name"}),
    "policy_changed": frozenset({"kind", "from", "to", "digest"}),
    "image_registered": frozenset({"image_id", "version", "digest", "agents", "tags"}),
    "image_deleted": frozenset({"image_id", "version", "digest"}),
    "secret_created": frozenset({"name"}),
    "secret_rotated": frozenset({"name"}),
    "secret_expiry_changed": frozenset({"name", "from", "to"}),
    "secret_mount_changed": frozenset({"name", "from", "to"}),
    "secret_deleted": frozenset({"name"}),
    "secret_delete_refused": frozenset({"name", "named_by", "held_by"}),
    "mcp_server_registered": frozenset({"name"}),
    "mcp_server_updated": frozenset({"name", "fields"}),
    "mcp_server_disabled": frozenset({"name", "runs"}),
    "mcp_server_enabled": frozenset({"name"}),
    "a2a_agent_registered": frozenset({"name"}),
    "a2a_agent_updated": frozenset({"name", "fields"}),
    "a2a_agent_disabled": frozenset({"name", "runs"}),
    "a2a_agent_enabled": frozenset({"name"}),
    "a2a_agent_card_fetched": frozenset({"name", "digest"}),
    "a2a_agent_card_pinned": frozenset({"name", "digest"}),
    "mcp_tools_listed": frozenset({"name", "tools"}),
    "profile_created": frozenset({"profile_id", "name"}),
    "profile_updated": frozenset({"profile_id", "name"}),
    "profile_deleted": frozenset({"profile_id", "name"}),
    "sandbox_profile_created": frozenset({"profile_id", "name"}),
    "sandbox_profile_updated": frozenset({"profile_id", "name"}),
    "sandbox_profile_deleted": frozenset({"profile_id", "name"}),
    "sandbox_branch_reported": frozenset({"key", "status", "profile", "exit_code"}),
    "sandbox_branch_deleted": frozenset({"key", "profile"}),
    "console_attached": frozenset({"mode"}),
    "console_typing": frozenset({"view", "mode"}),
    "a2a_run_task_sent": frozenset({"task_id", "serving_run_id", "peer", "served"}),
    "a2a_run_task_taken": frozenset({"task_id", "caller_run_id"}),
    "a2a_run_task_ended": frozenset({"task_id", "state"}),
    "browser_taken": frozenset(),
    "browser_handed_back": frozenset({"reason"}),
    "direct_console_set": frozenset({"enabled", "address", "port"}),
    "operator_credential_issued": frozenset({"expires_at"}),
    "operator_logged_out": frozenset(),
    "user_logged_in": frozenset({"expires_at"}),
    "user_login_refused": frozenset({"reason"}),
    "user_password_changed": frozenset(),
    "user_created": frozenset({"user_id", "name"}),
    "user_renamed": frozenset({"user_id", "from", "to"}),
    "user_deleted": frozenset({"user_id", "name"}),
    "user_password_reset": frozenset({"user_id", "name"}),
    "user_disabled": frozenset({"user_id", "name"}),
    "user_enabled": frozenset({"user_id", "name"}),
    "group_created": frozenset({"group_id", "name", "features"}),
    "group_changed": frozenset({"group_id", "name", "features", "from"}),
    "group_deleted": frozenset({"group_id", "name"}),
    "group_member_added": frozenset({"group_id", "group", "user_id", "user"}),
    "group_member_removed": frozenset({"group_id", "group", "user_id", "user"}),
    "runner_events_refused": frozenset({"count"}),
    "grant_refused": frozenset({"grant_id", "code"}),
    "grant_allowed": frozenset({"grant_id", "kind", "mode", "expires_at"}),
    "grant_denied": frozenset({"grant_id"}),
    "grant_revoked": frozenset({"grant_id"}),
    "grant_expired": frozenset({"grant_id"}),
    "grant_settings_changed": frozenset({"window_minutes", "was"}),
}

_VM = {"vm_id": Id, "run_id": Id}
_RUN = {"run_id": Id}
_NETWORK = {"run_id": Id, "protocol": Name, "host": Name, "rule": Name}
_SHELL = {"run_id": Id, "capability": Name, "path": GuestPath}
RUNNER_EVENTS: dict[str, dict[str, Any]] = {
    "runner_registered": {"runner_id": Id},
    "runner_credentials_dropped": {"runner_id": Id},
    "run_claimed": _RUN,
    "run_failed": _RUN | {"reason": Text},
    "orphan_destroyed": _VM,
    "lease_fenced": {"vms": Count},
    "image_cached": {"digest": Name},
    "image_rejected": {"digest": Name, "reason": Text},
    "vm_created": _VM,
    "vm_stopped": _VM,
    "vm_suspended": _VM,
    "vm_resumed": _VM,
    "workspace_shared": _RUN | {"mode": Literal["ro", "rw"]},
    "workspace_collected": _RUN | {"entries": Count, "rejected": Count},
    "merge_conflict": _RUN | {"conflicts": Count},
    "merge_applied": _RUN | {"applied": Count, "backed_up": Count, "exported": Count},
    "checkpoint_frozen": _RUN | {"seq": Count, "frozen_ms": Count},
    "checkpoint_collected": _RUN | {"seq": Count, "entries": Count, "rejected": Count},
    "checkpoint_conflict": _RUN | {"seq": Count, "conflicts": Count},
    "checkpoint_applied": _RUN
    | {"seq": Count, "applied": Count, "backed_up": Count, "exported": Count},
    "changes_archived": _VM,
    "vm_destroyed": _VM,
    "console_attached": _VM,
    "network_policy_configured": _RUN,
    "network_allowed": _NETWORK,
    "network_denied": _NETWORK | {"reason": Text},
    "shell_policy_configured": _RUN,
    "shell_allowed": _SHELL,
    "shell_denied": _SHELL | {"reason": Text},
    "mcp_attached": _RUN,
    "mcp_rejected": _RUN | {"reason": Text},
    "mcp_policy_configured": _RUN,
    "mcp_credentials_updated": _RUN | {"names": Text},
    "secret_mounted": _RUN | {"name": Name},
    "secret_file_read": _RUN | {"name": Name},
    "secret_read": _RUN | {"name": Name, "decision": Literal["allow", "deny"]},
    "mcp_call": _RUN
    | {
        "server": Name,
        "tool": Name,
        "resource": GuestPath,
        "decision": Literal["allow", "deny"],
        "duration_ms": Count,
        "category": Name,
        "rule": McpRule,
    },
    "model_policy_configured": _RUN,
    "model_attached": _RUN,
    "model_rejected": _RUN | {"reason": Text},
    "model_call": _RUN
    | {
        "provider": Name,
        "model": Name,
        "input_tokens": Count,
        "output_tokens": Count,
        "decision": Literal["allow", "deny"],
        "duration_ms": Count,
        "category": Name,
    },
    "grant_requested": _RUN
    | {
        "grant_id": Id,
        "kind": Name,
        "protocol": Name | None,
        "host": Name | None,
        "server": Name | None,
        "tool": Name | None,
        "capability": Name | None,
        "reason": Text,
    },
    "grant_used": _RUN | {"grant_id": Id},
    "a2a_policy_configured": _RUN,
    "a2a_task_sent": _RUN | {"peer": Name, "skill": Name, "task": Id},
    "a2a_task_ended": _RUN | {"peer": Name, "skill": Name, "task": Id, "state": Name},
    "sandbox_started": _RUN | {"sandbox": Name},
    "sandbox_stopped": _RUN | {"sandbox": Name},
    "sandbox_failed": _RUN | {"sandbox": Name, "reason": Text},
    "browser_started": _RUN,
    "browser_stopped": _RUN,
    "browser_failed": _RUN | {"reason": Text},
    "audit_dropped": {"dropped": Count},
}


def _schema(event: str, fields: dict[str, Any]) -> type[BaseModel]:
    required: dict[str, Any] = {name: (kind, ...) for name, kind in fields.items()}
    return create_model(
        f"{event}_fields", __config__=ConfigDict(extra="forbid", strict=True), **required
    )


_FIELDS = {event: _schema(event, fields) for event, fields in RUNNER_EVENTS.items()}


class RunnerEventIn(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    id: EventId
    at: Count
    event: str

    @model_validator(mode="after")
    def _known_fields(self) -> Self:
        fields = _FIELDS.get(self.event)
        if fields is None:
            raise ValueError(f"{self.event} is not a runner audit event")
        fields.model_validate(self.model_extra or {})
        return self

    @property
    def fields(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


def record(
    session: Session,
    event: str,
    *,
    actor: Actor,
    run_id: str | None = None,
    runner_id: str | None = None,
    **data: Any,
) -> str:
    unknown = sorted(set(data) - API_EVENTS[event])
    if unknown:
        raise ValueError(f"{event} does not carry {', '.join(unknown)}")
    at = now_ts()
    event_id = f"evt_{uuid4().hex}"
    session.add(
        AuditEvent(
            id=event_id,
            at=at,
            received_at=at,
            source="api",
            event=event,
            actor=actor,
            run_id=run_id,
            runner_id=runner_id,
            data=data,
        )
    )
    person = acting.get() if actor == "operator" else None
    if person is not None:
        link(session, event_id, person)
    return event_id


# Names the user an event is about when no request acts as them, as a refused login.
def link(session: Session, event_id: str, who: Who) -> None:
    session.add(AuditEventUser(event_id=event_id, user_id=who.user_id, user_name=who.name))


def users_of(session: Session, event_ids: Sequence[str]) -> dict[str, Who]:
    if not event_ids:
        return {}
    rows = session.exec(
        select(AuditEventUser).where(col(AuditEventUser.event_id).in_(list(event_ids)))
    ).all()
    return {row.event_id: Who(row.user_id, row.user_name) for row in rows}


def transitioned(
    session: Session,
    run_id: str,
    expected: RunStatus,
    target: RunStatus,
    reason: str | None,
    *,
    actor: Actor,
    runner_id: str | None = None,
) -> None:
    moved = {"from": str(expected), "to": str(target), "reason": reason}
    record(
        session,
        "run_transition",
        actor=actor,
        run_id=run_id,
        runner_id=runner_id,
        **moved,
    )


def _held(session: Session, runner_id: str, run_ids: set[str], now: int) -> set[str]:
    if not run_ids:
        return set()
    statement = (
        select(Run.id)
        .join(Lease, col(Run.lease_id) == col(Lease.id))
        .where(
            col(Lease.runner_id) == runner_id,
            col(Lease.expired_at).is_(None),
            col(Lease.expires_at) > now,
            col(Run.id).in_(run_ids),
        )
    )
    return set(session.exec(statement).all())


def _stored(session: Session, ids: list[str]) -> set[str]:
    return set(session.exec(select(AuditEvent.id).where(col(AuditEvent.id).in_(ids))).all())


def parse_events(raw: Sequence[dict[str, Any]]) -> tuple[list[RunnerEventIn], list[str | None]]:
    """An invalid event is refused alone, so one guest-fed field cannot sink the batch."""
    events: list[RunnerEventIn] = []
    invalid: list[str | None] = []
    for item in raw:
        try:
            events.append(RunnerEventIn.model_validate(item))
        except ValidationError:
            event_id = item.get("id")
            valid_id = isinstance(event_id, str) and _EVENT_ID.fullmatch(event_id)
            invalid.append(event_id if valid_id else None)
    return events, invalid


def ingest(
    session: Session,
    runner_id: str,
    events: Sequence[RunnerEventIn],
    now: int,
    invalid: Sequence[str | None] = (),
) -> tuple[int, list[str]]:
    run_ids = {e.fields["run_id"] for e in events if "run_id" in e.fields}
    held = _held(session, runner_id, run_ids, now)
    foreign = [e.id for e in events if "run_id" in e.fields and e.fields["run_id"] not in held]
    refused = foreign + [event_id for event_id in invalid if event_id]
    for attempt in range(2):
        seen = _stored(session, [event.id for event in events]) | set(foreign)
        received = now_ts()
        accepted = 0
        for event in events:
            if event.id in seen:
                continue
            seen.add(event.id)
            fields = event.fields
            session.add(
                AuditEvent(
                    id=event.id,
                    at=event.at,
                    received_at=received,
                    source="runner",
                    event=event.event,
                    actor="runner",
                    run_id=fields.pop("run_id", None),
                    vm_id=fields.pop("vm_id", None),
                    runner_id=runner_id,
                    data=fields,
                )
            )
            accepted += 1
        if foreign or invalid:
            record(
                session,
                "runner_events_refused",
                actor="runner",
                runner_id=runner_id,
                count=len(foreign) + len(invalid),
            )
        try:
            session.commit()
        except Exception:
            # A retried batch raced this one; the second pass skips what it stored.
            session.rollback()
            if attempt == 1:
                raise
            continue
        return accepted, refused
    raise AssertionError("unreachable")


def timeline(session: Session, run_id: str, limit: int) -> Sequence[AuditEvent]:
    statement = (
        select(AuditEvent)
        .where(col(AuditEvent.run_id) == run_id)
        .order_by(col(AuditEvent.at), col(AuditEvent.seq))
        .limit(limit)
    )
    return session.exec(statement).all()


def names_secret(name: str) -> Any:
    names: Any = col(AuditEvent.data)["names"].as_string()
    return names.contains(f'"{name}"', autoescape=True)


def search(
    session: Session,
    *,
    runner_id: str | None,
    events: Sequence[str],
    since: int | None,
    after: int | None,
    limit: int,
    newest_first: bool = False,
    image_id: str | None = None,
    profile_id: str | None = None,
    run_id: str | None = None,
    secret: str | None = None,
    decision: str | None = None,
    server: str | None = None,
) -> Sequence[AuditEvent]:
    statement = select(AuditEvent)
    if run_id is not None:
        statement = statement.where(col(AuditEvent.run_id) == run_id)
    if runner_id is not None:
        statement = statement.where(col(AuditEvent.runner_id) == runner_id)
    if image_id is not None:
        booting = select(Run.id).where(col(Run.spec)[("image", "id")].as_string() == image_id)
        catalog = and_(
            col(AuditEvent.event).in_(("image_registered", "image_deleted")),
            col(AuditEvent.data)["image_id"].as_string() == image_id,
        )
        statement = statement.where(or_(catalog, col(AuditEvent.run_id).in_(booting)))
    if profile_id is not None:
        copied = select(Run.id).where(col(Run.profile_id) == profile_id)
        own = and_(
            col(AuditEvent.event).startswith("profile_"),
            col(AuditEvent.data)["profile_id"].as_string() == profile_id,
        )
        statement = statement.where(or_(own, col(AuditEvent.run_id).in_(copied)))
    if secret is not None:
        own = and_(
            col(AuditEvent.event).startswith("secret_"),
            col(AuditEvent.data)["name"].as_string() == secret,
        )
        issued = and_(col(AuditEvent.event) == "credentials_issued", names_secret(secret))
        statement = statement.where(or_(own, issued))
    if events:
        statement = statement.where(col(AuditEvent.event).in_(events))
    if decision is not None:
        statement = statement.where(col(AuditEvent.data)["decision"].as_string() == decision)
    if server is not None:
        statement = statement.where(col(AuditEvent.data)["server"].as_string() == server)
    if since is not None:
        statement = statement.where(col(AuditEvent.at) >= since)
    if after is not None:
        statement = statement.where(col(AuditEvent.seq) > after)
    order = col(AuditEvent.seq).desc() if newest_first else col(AuditEvent.seq)
    return session.exec(statement.order_by(order).limit(limit)).all()


def find(session: Session, event_id: str) -> AuditEvent:
    found = session.exec(select(AuditEvent).where(col(AuditEvent.id) == event_id)).first()
    if found is None:
        raise NotFoundError(f"audit event {event_id} does not exist", code="audit_event_not_found")
    return found


DAY = 86_400
DENIALS = {"network_denied": "network", "shell_denied": "shell"}
# These gates write one event per call, and a denial is the call's decision.
DECIDED = {"mcp_call": "mcp", "model_call": "model"}


class Summary(BaseModel):
    total: int
    last_seq: int | None
    events_24h: int
    sources: list[str]
    denials: dict[str, int]
    refused_24h: int
    spool_lag: int | None


def _count(session: Session, *where: Any) -> int:
    return session.exec(select(func.count()).select_from(AuditEvent).where(*where)).one()


def summary(session: Session, now: int) -> Summary:
    since = col(AuditEvent.at) >= now - DAY
    denials = {
        gate: _count(session, since, col(AuditEvent.event) == name)
        for name, gate in DENIALS.items()
    }
    denied = col(AuditEvent.data)["decision"].as_string() == "deny"
    for name, gate in DECIDED.items():
        denials[gate] = _count(session, since, col(AuditEvent.event) == name, denied)
    refused = session.exec(
        select(AuditEvent.data).where(since, col(AuditEvent.event) == "runner_events_refused")
    ).all()
    runner_events = select(AuditEvent).where(col(AuditEvent.source) == "runner")
    latest = session.exec(runner_events.order_by(col(AuditEvent.seq).desc())).first()
    sources = session.exec(select(AuditEvent.source).where(since).distinct()).all()
    return Summary(
        total=_count(session),
        last_seq=session.exec(select(func.max(AuditEvent.seq))).one(),
        events_24h=_count(session, since),
        sources=sorted(sources),
        denials=denials,
        refused_24h=sum(int(data["count"]) for data in refused),
        spool_lag=None if latest is None else max(latest.received_at - latest.at, 0),
    )
