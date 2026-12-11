import hashlib
import secrets
from dataclasses import dataclass

from sqlmodel import Session, col, delete, update

from naos_api import audit, credentials, users
from naos_api.audit import Who
from naos_api.errors import DirectConsoleOffError, DirectConsoleRunError, NotFoundError
from naos_api.features import Feature
from naos_api.lifecycle import RunStatus
from naos_api.models import ConsoleTicket, Lease, Run, Runner, RunnerDirectConsole

TICKET_SECONDS = 30
# A guest console exists from boot until the VM is gone.
RUNNING = frozenset({RunStatus.STARTING, RunStatus.STARTED, RunStatus.STOPPING})


@dataclass(frozen=True)
class Issued:
    address: str
    port: int
    fingerprint: str
    ticket: str
    expires_at: int


@dataclass(frozen=True)
class Redeemed:
    who: Who
    credential: str


def _digest(ticket: str) -> str:
    return hashlib.sha256(ticket.encode()).hexdigest()


def setting(session: Session, runner_id: str) -> RunnerDirectConsole | None:
    return session.get(RunnerDirectConsole, runner_id)


def configure(
    session: Session, runner_id: str, enabled: bool, address: str, port: int, now: int
) -> RunnerDirectConsole:
    if session.get(Runner, runner_id) is None:
        raise NotFoundError(f"runner {runner_id} does not exist", code="runner_not_found")
    row = setting(session, runner_id) or RunnerDirectConsole(
        runner_id=runner_id, enabled=enabled, address=address, port=port, updated_at=now
    )
    row.enabled, row.address, row.port, row.updated_at = enabled, address, port, now
    session.add(row)
    audit.record(
        session,
        "direct_console_set",
        actor="operator",
        runner_id=runner_id,
        enabled=enabled,
        address=address,
        port=port,
    )
    session.commit()
    session.refresh(row)
    return row


def port_of(session: Session, runner_id: str) -> int | None:
    row = setting(session, runner_id)
    return row.port if row is not None and row.enabled else None


# The runner names the certificate it serves; the CLI pins it, so no CA stands behind it.
def reported(session: Session, runner_id: str, fingerprint: str, now: int) -> None:
    row = setting(session, runner_id)
    if row is None or row.fingerprint == fingerprint:
        return
    row.fingerprint, row.updated_at = fingerprint, now
    session.add(row)


def issue(session: Session, run_id: str, who: Who, credential: str, now: int) -> Issued:
    run = session.get(Run, run_id)
    if run is None:
        raise NotFoundError(f"run {run_id} does not exist", code="run_not_found")
    lease = session.get(Lease, run.lease_id) if run.lease_id else None
    if run.status not in RUNNING or lease is None:
        raise DirectConsoleRunError(f"run #{run.seq} is {run.status}: its VM is not running")
    runner_id = lease.runner_id
    row = setting(session, runner_id)
    if row is None or not row.enabled or row.fingerprint is None:
        raise DirectConsoleOffError(f"runner {runner_id} takes no direct attach")
    session.exec(delete(ConsoleTicket).where(col(ConsoleTicket.expires_at) < now))
    ticket = secrets.token_urlsafe(32)
    expires_at = now + TICKET_SECONDS
    session.add(
        ConsoleTicket(
            digest=_digest(ticket),
            run_id=run_id,
            runner_id=runner_id,
            user_id=who.user_id,
            user_name=who.name,
            credential=credential,
            expires_at=expires_at,
        )
    )
    session.commit()
    return Issued(row.address, row.port, row.fingerprint, ticket, expires_at)


def holds(session: Session, runner_id: str, user_id: str, credential: str, now: int) -> bool:
    row = setting(session, runner_id)
    principal = users.principal_of(session, user_id)
    return (
        row is not None
        and row.enabled
        and principal is not None
        and Feature.RUNS_OPERATE in principal.features
        and credentials.login_holds(session, credential, now)
    )


# Taken once, by the runner the ticket names, for the run it names, before it lapses.
def redeem(session: Session, runner_id: str, run_id: str, ticket: str, now: int) -> Redeemed | None:
    digest = _digest(ticket)
    taken = session.exec(
        update(ConsoleTicket)
        .where(
            col(ConsoleTicket.digest) == digest,
            col(ConsoleTicket.run_id) == run_id,
            col(ConsoleTicket.runner_id) == runner_id,
            col(ConsoleTicket.redeemed_at).is_(None),
            col(ConsoleTicket.expires_at) >= now,
        )
        .values(redeemed_at=now)
    )
    session.commit()
    if taken.rowcount != 1:
        return None
    row = session.get(ConsoleTicket, digest)
    if row is None or not holds(session, runner_id, row.user_id, row.credential, now):
        return None
    who = Who(row.user_id, row.user_name)
    event_id = audit.record(
        session, "console_attached", actor="operator", run_id=run_id, mode="direct"
    )
    audit.link(session, event_id, who)
    session.commit()
    return Redeemed(who, row.credential)


def typing(session: Session, run_id: str, who: Who) -> None:
    event_id = audit.record(
        session, "console_typing", actor="operator", run_id=run_id, view="terminal", mode="direct"
    )
    audit.link(session, event_id, who)
    session.commit()
