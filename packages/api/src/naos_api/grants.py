import re
from collections.abc import Sequence
from copy import deepcopy
from enum import StrEnum
from typing import Any, Literal

from sqlmodel import Session, col, func, select, update

from naos_api import audit, runs
from naos_api.errors import (
    DomainError,
    GrantRunError,
    GrantStateError,
    NotFoundError,
    PolicyError,
)
from naos_api.lifecycle import RunStatus
from naos_api.mcp import BUILT_IN
from naos_api.models import GrantSettings, McpServer, Run, RunGrant
from naos_api.network import resolve_host
from naos_api.shell import CAPABILITIES
from naos_api.spec import PolicyKind

Kind = Literal["network", "mcp", "shell"]
Mode = Literal["once", "timed", "run"]
KINDS: tuple[Kind, ...] = ("network", "mcp", "shell")
MAX_PENDING = 3
MAX_ACTIVE = 32
MAX_REASON = 300
DEFAULT_WINDOW = 60
MAX_WINDOW = 1440
GRANT_ID = re.compile(r"grant_[0-9a-f]{32}")
SERVER = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
TOOL = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]+")


class GrantStatus(StrEnum):
    PENDING = "pending"
    ALLOWED = "allowed"
    DENIED = "denied"
    USED = "used"
    EXPIRED = "expired"
    REVOKED = "revoked"
    REFUSED = "refused"


G = GrantStatus


def window(session: Session) -> int:
    settings = session.get(GrantSettings, 1)
    return settings.window_minutes if settings else DEFAULT_WINDOW


def settings_of(session: Session) -> GrantSettings:
    return session.get(GrantSettings, 1) or GrantSettings(id=1, window_minutes=DEFAULT_WINDOW)


def set_window(session: Session, minutes: int, by: str, now: int) -> GrantSettings:
    held = session.get(GrantSettings, 1)
    was = held.window_minutes if held else DEFAULT_WINDOW
    if held is None:
        session.add(GrantSettings(id=1, window_minutes=minutes, updated_by=by, updated_at=now))
    else:
        held.window_minutes, held.updated_by, held.updated_at = minutes, by, now
    audit.record(
        session, "grant_settings_changed", actor="operator", window_minutes=minutes, was=was
    )
    session.commit()
    return settings_of(session)


def get(session: Session, run_id: str, grant_id: str) -> RunGrant:
    grant = session.get(RunGrant, grant_id)
    if grant is None or grant.run_id != run_id:
        raise NotFoundError(f"run {run_id} has no grant {grant_id}", code="grant_not_found")
    return grant


def list_of(session: Session, run_id: str, now: int) -> Sequence[RunGrant]:
    runs.get_run(session, run_id)
    expire(session, run_id, now)
    return session.exec(
        select(RunGrant).where(col(RunGrant.run_id) == run_id).order_by(col(RunGrant.seq))
    ).all()


def list_held(session: Session, run_id: str, limit: int = 50) -> list[RunGrant]:
    statement = select(RunGrant).where(col(RunGrant.run_id) == run_id)
    return list(
        reversed(session.exec(statement.order_by(col(RunGrant.seq).desc()).limit(limit)).all())
    )


def pending_counts(session: Session, run_ids: Sequence[str]) -> dict[str, int]:
    if not run_ids:
        return {}
    statement = (
        select(RunGrant.run_id, func.count())
        .where(col(RunGrant.run_id).in_(run_ids), col(RunGrant.status) == G.PENDING)
        .group_by(col(RunGrant.run_id))
    )
    return dict(session.exec(statement).all())


def _active(grant: RunGrant, now: int) -> bool:
    if grant.status != G.ALLOWED:
        return False
    return grant.expires_at is None or grant.expires_at > now


def expire(session: Session, run_id: str, now: int) -> None:
    """A timed grant past its window, and every open grant of a Run that stopped working, ends."""
    run = session.get(Run, run_id)
    working = run is not None and run.status is RunStatus.STARTED
    statement = select(RunGrant).where(
        col(RunGrant.run_id) == run_id, col(RunGrant.status).in_([G.PENDING, G.ALLOWED])
    )
    for grant in session.exec(statement).all():
        lapsed = grant.status == G.ALLOWED and not _active(grant, now)
        if working and not lapsed:
            continue
        moved = session.exec(
            update(RunGrant)
            .where(col(RunGrant.id) == grant.id, col(RunGrant.status) == grant.status)
            .values(status=G.EXPIRED, updated_at=now)
        ).rowcount
        if moved:
            audit.record(session, "grant_expired", actor="system", run_id=run_id, grant_id=grant.id)
    session.commit()


def _target(fields: dict[str, Any]) -> dict[str, Any]:
    kind = fields.get("kind")
    if kind == "network":
        protocol = fields.get("protocol") or "https"
        host = fields.get("host")
        if protocol not in ("http", "https") or not isinstance(host, str):
            raise PolicyError("a network grant names a protocol and a host", code="grant_invalid")
        return {"protocol": protocol, "host": resolve_host(host)}
    if kind == "mcp":
        server, tool = fields.get("server"), fields.get("tool")
        if not isinstance(server, str) or not SERVER.fullmatch(server) or server in BUILT_IN:
            raise PolicyError("an mcp grant names a registered server", code="grant_invalid")
        if tool is not None and (not isinstance(tool, str) or not TOOL.fullmatch(tool)):
            raise PolicyError("an mcp grant names one exact tool", code="grant_invalid")
        return {"server": server, "tool": tool}
    if kind == "shell":
        capability = fields.get("capability")
        if capability not in CAPABILITIES:
            raise PolicyError("a shell grant names a capability", code="grant_invalid")
        return {"capability": capability}
    raise PolicyError("a grant is of kind network, mcp or shell", code="grant_invalid")


def _server(session: Session, name: str) -> dict[str, Any]:
    server = session.exec(select(McpServer).where(col(McpServer.name) == name)).first()
    if server is None:
        raise PolicyError(f"mcp server {name} does not exist", code="mcp_server_unknown")
    if server.disabled_at is not None:
        raise PolicyError(f"mcp server {name} is disabled", code="mcp_server_disabled")
    return {
        "name": server.name,
        "url": server.url,
        "credential": server.credential,
        "timeout_seconds": server.timeout_seconds,
        "max_calls_per_minute": server.max_calls_per_minute,
    }


def _refusal(session: Session, run: Run | None, target: dict[str, Any], kind: str) -> str | None:
    if run is None or run.status is not RunStatus.STARTED:
        return "grant_run_not_started"
    held = session.exec(
        select(RunGrant).where(
            col(RunGrant.run_id) == run.id, col(RunGrant.status).in_([G.PENDING, G.ALLOWED])
        )
    ).all()
    if sum(1 for grant in held if grant.status == G.PENDING) >= MAX_PENDING:
        return "grant_limit"
    if len(held) >= MAX_ACTIVE:
        return "grant_limit"
    if any(grant.kind == kind and grant.target == target for grant in held):
        return "grant_repeated"
    return None


def request(
    session: Session, run_id: str, grant_id: str, fields: dict[str, Any], now: int
) -> RunGrant | None:
    """Files what the agent asked for; a request the broker already sent is filed once."""
    if not GRANT_ID.fullmatch(grant_id) or session.get(RunGrant, grant_id) is not None:
        return None
    run = session.exec(select(Run).where(col(Run.id) == run_id).with_for_update()).first()
    kind = str(fields.get("kind"))
    reason = _CONTROL.sub(" ", str(fields.get("reason") or ""))[:MAX_REASON].strip()
    code: str | None
    try:
        target = _target(fields)
        if kind == "mcp":
            _server(session, target["server"])
        code = _refusal(session, run, target, kind)
    except DomainError as err:
        target, code = {}, err.code
    last = session.exec(select(func.max(RunGrant.seq)).where(col(RunGrant.run_id) == run_id)).one()
    grant = RunGrant(
        id=grant_id,
        run_id=run_id,
        seq=(last or 0) + 1,
        kind=kind if kind in KINDS else "unknown",
        target=target,
        reason=reason,
        status=G.REFUSED if code else G.PENDING,
        code=code,
        created_at=now,
        updated_at=now,
    )
    session.add(grant)
    if code:
        audit.record(
            session, "grant_refused", actor="runner", run_id=run_id, grant_id=grant_id, code=code
        )
    session.commit()
    return grant


def used(session: Session, run_id: str, grant_id: str, now: int) -> None:
    session.exec(
        update(RunGrant)
        .where(
            col(RunGrant.id) == grant_id,
            col(RunGrant.run_id) == run_id,
            col(RunGrant.status) == G.ALLOWED,
            col(RunGrant.mode) == "once",
        )
        .values(status=G.USED, updated_at=now)
    )
    session.commit()


def _decided(
    session: Session, run_id: str, grant_id: str, expected: GrantStatus, now: int, **values: Any
) -> RunGrant:
    moved = session.exec(
        update(RunGrant)
        .where(
            col(RunGrant.id) == grant_id,
            col(RunGrant.run_id) == run_id,
            col(RunGrant.status) == expected,
        )
        .values(updated_at=now, **values)
    ).rowcount
    if not moved:
        code = "grant_not_pending" if expected == G.PENDING else "grant_not_active"
        raise GrantStateError(f"grant {grant_id} of run {run_id} is not {expected}", code=code)
    grant = get(session, run_id, grant_id)
    session.refresh(grant)
    return grant


def allow(session: Session, run_id: str, grant_id: str, mode: Mode, by: str, now: int) -> RunGrant:
    expire(session, run_id, now)
    grant = get(session, run_id, grant_id)
    run = runs.get_run(session, run_id)
    if run.status is not RunStatus.STARTED:
        raise GrantRunError(f"run {run_id} is {run.status}")
    if grant.status != G.PENDING:
        raise GrantStateError(f"grant {grant_id} of run {run_id} is {grant.status}")
    server = _server(session, grant.target["server"]) if grant.kind == "mcp" else None
    expires_at = now + window(session) * 60 if mode == "timed" else None
    grant = _decided(
        session,
        run_id,
        grant_id,
        G.PENDING,
        now,
        status=G.ALLOWED,
        mode=mode,
        expires_at=expires_at,
        server=server,
        decided_by=by,
        decided_at=now,
    )
    audit.record(
        session,
        "grant_allowed",
        actor="operator",
        run_id=run_id,
        grant_id=grant_id,
        kind=grant.kind,
        mode=mode,
        expires_at=expires_at,
    )
    session.commit()
    return grant


def deny(session: Session, run_id: str, grant_id: str, by: str, now: int) -> RunGrant:
    get(session, run_id, grant_id)
    grant = _decided(
        session, run_id, grant_id, G.PENDING, now, status=G.DENIED, decided_by=by, decided_at=now
    )
    audit.record(session, "grant_denied", actor="operator", run_id=run_id, grant_id=grant_id)
    session.commit()
    return grant


def revoke(session: Session, run_id: str, grant_id: str, by: str, now: int) -> RunGrant:
    expire(session, run_id, now)
    get(session, run_id, grant_id)
    grant = _decided(
        session, run_id, grant_id, G.ALLOWED, now, status=G.REVOKED, decided_by=by, decided_at=now
    )
    audit.record(session, "grant_revoked", actor="operator", run_id=run_id, grant_id=grant_id)
    session.commit()
    return grant


def _rule(server: str, tool: str, grant: RunGrant, **arguments: Any) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "server": server,
        "tool": tool,
        "effect": "allow",
        "arguments": arguments,
        "max_calls_per_minute": None,
        "max_calls": 1 if grant.mode == "once" else None,
        "grant": grant.id,
    }
    if grant.mode == "timed":
        rule["until"] = grant.expires_at
    return rule


# A gate serves a grant allowed once only to the call the broker charged to it.
def _held(grant: RunGrant) -> dict[str, Any]:
    return {"grant": grant.id, "once": grant.mode == "once", "until": grant.expires_at}


def layered(
    session: Session, run: Run, policies: dict[PolicyKind, dict[str, Any] | None], now: int
) -> dict[PolicyKind, dict[str, Any] | None]:
    """The Run's documents with its live grants on top; grant rules follow the policy's own."""
    statement = select(RunGrant).where(
        col(RunGrant.run_id) == run.id, col(RunGrant.status) == G.ALLOWED
    )
    live = [
        grant
        for grant in session.exec(statement.order_by(col(RunGrant.seq)))
        if _active(grant, now)
    ]
    if not live:
        return policies
    held = policies[PolicyKind.MCP]
    mcp = deepcopy(held) if held else {"servers": [], "rules": [], "secrets": []}
    network = deepcopy(policies[PolicyKind.NETWORK]) or {"allow": [], "deny": []}
    shell = deepcopy(policies[PolicyKind.SHELL]) or {"allow": []}
    touched: set[PolicyKind] = {PolicyKind.MCP}
    for grant in live:
        target = grant.target
        if grant.kind == "network":
            prefix = f"{target['protocol']}://{target['host']}"
            mcp["rules"].append(_rule("network", "http_request", grant, url={"prefix": prefix}))
            host = {"protocol": target["protocol"], "host": target["host"], "ip": None}
            network["allow"].append(host | _held(grant))
            touched.add(PolicyKind.NETWORK)
        elif grant.kind == "shell":
            mcp["rules"].append(_rule("shell", target["capability"], grant))
            shell.setdefault("grants", []).append(
                {"capability": target["capability"]} | _held(grant)
            )
            touched.add(PolicyKind.SHELL)
        elif grant.kind == "mcp" and grant.server is not None:
            mcp["rules"].append(_rule(target["server"], target["tool"] or "*", grant))
            if all(server["name"] != grant.server["name"] for server in mcp["servers"]):
                mcp["servers"].append(grant.server)
    layered_policies = dict(policies)
    layered_policies[PolicyKind.MCP] = mcp
    if PolicyKind.NETWORK in touched:
        layered_policies[PolicyKind.NETWORK] = network
    if PolicyKind.SHELL in touched:
        layered_policies[PolicyKind.SHELL] = shell
    return layered_policies


def wire(grants: Sequence[RunGrant]) -> list[dict[str, Any]]:
    return [
        {
            "id": grant.id,
            "seq": grant.seq,
            "kind": grant.kind,
            "target": grant.target,
            "status": grant.status,
            "code": grant.code,
            "mode": grant.mode,
            "expires_at": grant.expires_at,
        }
        for grant in grants
    ]
