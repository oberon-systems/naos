import asyncio
import json
import re
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, Field, StrictInt, model_validator
from sqlmodel import Session, col, select, update

from naos_api import audit
from naos_api.a2a import AgentName, agent_names
from naos_api.content_hub import ContentHub, Piece
from naos_api.db import Database
from naos_api.errors import (
    ContentUnavailableError,
    NotFoundError,
    PolicyError,
    ServerConflictError,
)
from naos_api.lifecycle import TERMINAL, RunStatus
from naos_api.mcp import RawUrl, server_url
from naos_api.models import A2aAgent, A2aAgentCard, Policy, Run, RunA2a
from naos_api.secrets import SecretName, issue_credentials
from naos_api.spec import PolicyKind, StrictModel

Timeout = Annotated[StrictInt, Field(ge=1, le=45)]
Calls = Annotated[StrictInt, Field(ge=1, le=600)]
InputBytes = Annotated[StrictInt, Field(ge=1024, le=1 << 20)]
HeaderName = Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,64}$")]
Auth = Literal["bearer", "header"]
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# The runner sets these itself, so a credential header cannot replace them.
RESERVED = frozenset(
    {"host", "content-type", "content-length", "connection", "transfer-encoding", "a2a-version"}
)
# The answer travels as one range of the content socket, so it fits one.
ANSWER_BYTES = 256 * 1024
MAX_SECONDS = 8
CREDENTIAL_SECONDS = 60
MAX_PROBLEM = 300
ENTRY = (
    "card_url",
    "card_digest",
    "interface_url",
    "credential",
    "auth",
    "header",
    "timeout_seconds",
    "max_calls_per_minute",
    "max_input_bytes",
)


def _header(auth: str, header: str | None, credential: str | None) -> None:
    if auth == "header" and (header is None or credential is None):
        raise PolicyError(
            "an agent that sends its credential in a header names the header and the credential",
            code="a2a_header_missing",
        )
    if auth == "bearer" and header is not None:
        raise PolicyError("a bearer credential names no header", code="a2a_header_unused")
    if header is not None and header.lower() in RESERVED:
        raise PolicyError(f"the header {header} is the runner's own", code="a2a_header_reserved")


class AgentCreate(StrictModel):
    name: AgentName
    card_url: RawUrl
    credential: SecretName | None = None
    auth: Auth = "bearer"
    header: HeaderName | None = None
    timeout_seconds: Timeout = 30
    max_calls_per_minute: Calls = 60
    max_input_bytes: InputBytes = 64 * 1024

    @model_validator(mode="after")
    def _auth(self) -> Self:
        _header(self.auth, self.header, self.credential)
        return self


class AgentPatch(StrictModel):
    card_url: RawUrl | None = None
    credential: SecretName | None = None
    auth: Auth | None = None
    header: HeaderName | None = None
    timeout_seconds: Timeout | None = None
    max_calls_per_minute: Calls | None = None
    max_input_bytes: InputBytes | None = None


class AgentRun(BaseModel):
    run_id: str
    seq: int
    status: RunStatus
    current: bool


class AgentView(BaseModel):
    id: str
    name: str
    card_url: str
    credential: str | None
    auth: Auth
    header: str | None
    timeout_seconds: int
    max_calls_per_minute: int
    max_input_bytes: int
    card_digest: str | None
    interface_url: str | None
    pinned_at: int | None
    disabled_at: int | None
    created_at: int
    updated_at: int
    policies: list[str] = []
    runs: list[AgentRun] = []


class CardView(BaseModel):
    agent: str
    card: dict[str, Any] | None
    digest: str | None
    interface_url: str | None
    problem: str | None
    runner_id: str | None
    fetched_at: int | None
    pinned_digest: str | None
    # False when no runner answered and the card is the one kept from the last answer.
    live: bool
    failure: str | None = None


def _find(session: Session, name: str) -> A2aAgent | None:
    return session.exec(select(A2aAgent).where(col(A2aAgent.name) == name)).first()


def get_agent_row(session: Session, name: str) -> A2aAgent:
    agent = _find(session, name)
    if agent is None:
        raise NotFoundError(f"a2a agent {name} does not exist", code="a2a_agent_not_found")
    return agent


# Policy documents are JSON, so the agents they name are read in Python, not queried.
def _naming(session: Session) -> dict[str, list[str]]:
    naming: dict[str, list[str]] = {}
    statement = select(Policy).where(col(Policy.kind) == PolicyKind.A2A).order_by(col(Policy.id))
    for policy in session.exec(statement).all():
        for name in sorted(set(agent_names(policy.document))):
            naming.setdefault(name, []).append(policy.id)
    return naming


def _holding(session: Session) -> dict[str, list[AgentRun]]:
    entries = {agent.name: agent for agent in session.exec(select(A2aAgent)).all()}
    statement = (
        select(Run, RunA2a)
        .join(RunA2a, col(RunA2a.run_id) == col(Run.id))
        .where(col(Run.status).not_in(TERMINAL))
        .order_by(col(Run.seq))
    )
    holding: dict[str, list[AgentRun]] = {}
    for run, held in session.exec(statement).all():
        for peer in held.document.get("peers", []):
            name = peer.get("agent")
            if name is None:
                continue
            entry = entries.get(name)
            current = entry is not None and all(
                peer.get(key) == getattr(entry, key) for key in ENTRY
            )
            holder = AgentRun(run_id=run.id, seq=run.seq, status=run.status, current=current)
            holding.setdefault(name, []).append(holder)
    return holding


def view_agents(session: Session, agents: list[A2aAgent]) -> list[AgentView]:
    if not agents:
        return []
    naming, holding = _naming(session), _holding(session)
    return [
        AgentView(
            policies=naming.get(agent.name, []),
            runs=holding.get(agent.name, []),
            **agent.model_dump(),
        )
        for agent in agents
    ]


def list_agents(session: Session) -> list[AgentView]:
    statement = select(A2aAgent).order_by(col(A2aAgent.created_at).desc(), col(A2aAgent.name))
    return view_agents(session, list(session.exec(statement).all()))


def register_agent(session: Session, body: AgentCreate) -> A2aAgent:
    taken = ServerConflictError(
        f"a2a agent {body.name} already exists", code="a2a_agent_name_taken"
    )
    if _find(session, body.name) is not None:
        raise taken
    agent = A2aAgent(
        id=f"a2aagt_{uuid4().hex}",
        name=body.name,
        card_url=server_url(body.card_url),
        credential=body.credential,
        auth=body.auth,
        header=body.header,
        timeout_seconds=body.timeout_seconds,
        max_calls_per_minute=body.max_calls_per_minute,
        max_input_bytes=body.max_input_bytes,
    )
    session.add(agent)
    audit.record(session, "a2a_agent_registered", actor="operator", name=body.name)
    try:
        session.commit()
    except Exception:
        session.rollback()
        if _find(session, body.name) is None:
            raise
        raise taken from None
    return agent


def patch_agent(session: Session, name: str, body: AgentPatch, now: int) -> A2aAgent:
    agent = get_agent_row(session, name)
    fields = sorted(body.model_fields_set)
    if not fields:
        raise PolicyError(
            "an agent change must name the card url, the credential, the auth or a limit",
            code="a2a_agent_change_empty",
        )
    for field in fields:
        value = getattr(body, field)
        if value is None and field not in ("credential", "header"):
            raise PolicyError(f"{field} cannot be null", code="a2a_agent_field_null")
        setattr(agent, field, server_url(value) if field == "card_url" else value)
    _header(agent.auth, agent.header, agent.credential)
    # A card from another place is another agent: the operator reads and pins it again.
    if "card_url" in fields:
        agent.card_digest = agent.interface_url = agent.pinned_at = None
        held = session.get(A2aAgentCard, name)
        if held is not None:
            session.delete(held)
    agent.updated_at = now
    session.add(agent)
    audit.record(session, "a2a_agent_updated", actor="operator", name=name, fields=fields)
    session.commit()
    session.refresh(agent)
    return agent


# Only a Run still PENDING loses the agent; the status in the WHERE keeps a started one whole.
def _strip(session: Session, name: str) -> int:
    statement = select(RunA2a).join(Run, col(Run.id) == col(RunA2a.run_id))
    stripped = 0
    for held in session.exec(statement.where(col(Run.status) == RunStatus.PENDING)).all():
        peers = held.document.get("peers", [])
        kept = [peer for peer in peers if peer.get("agent") != name]
        if len(kept) == len(peers):
            continue
        pending = select(Run.id).where(col(Run.status) == RunStatus.PENDING)
        result = session.exec(
            update(RunA2a)
            .where(col(RunA2a.run_id) == held.run_id, col(RunA2a.run_id).in_(pending))
            .values(document=held.document | {"peers": kept})
        )
        stripped += result.rowcount
    return stripped


def disable_agent(session: Session, name: str, now: int) -> A2aAgent:
    agent = get_agent_row(session, name)
    if agent.disabled_at is not None:
        return agent
    agent.disabled_at = agent.updated_at = now
    session.add(agent)
    runs = _strip(session, name)
    audit.record(session, "a2a_agent_disabled", actor="operator", name=name, runs=runs)
    session.commit()
    session.refresh(agent)
    return agent


def enable_agent(session: Session, name: str, now: int) -> A2aAgent:
    agent = get_agent_row(session, name)
    if agent.disabled_at is None:
        return agent
    agent.disabled_at = None
    agent.updated_at = now
    session.add(agent)
    audit.record(session, "a2a_agent_enabled", actor="operator", name=name)
    session.commit()
    session.refresh(agent)
    return agent


def _origin(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.scheme, parts.netloc


def _card_view(agent: A2aAgent, held: A2aAgentCard | None, live: bool) -> CardView:
    return CardView(
        agent=agent.name,
        card=held.card if held else None,
        digest=held.digest if held else None,
        interface_url=held.interface_url if held else None,
        problem=held.problem if held else None,
        runner_id=held.runner_id if held else None,
        fetched_at=held.fetched_at if held else None,
        pinned_digest=agent.card_digest,
        live=live,
    )


def kept_card(session: Session, name: str) -> CardView:
    agent = get_agent_row(session, name)
    return _card_view(agent, session.get(A2aAgentCard, name), live=False)


def _asked(session: Session, name: str, now: int) -> tuple[dict[str, Any], int]:
    agent = get_agent_row(session, name)
    value = None
    if agent.credential:
        issued = issue_credentials(session, [agent.credential], now, CREDENTIAL_SECONDS)
        if agent.credential not in issued:
            raise ContentUnavailableError(
                f"the credential {agent.credential} of {name} is missing or expired",
                code="a2a_credential_missing",
            )
        value = issued[agent.credential].value
    doc = {key: getattr(agent, key) for key in ("name", *ENTRY)}
    return {"agent": doc, "credential": value}, agent.timeout_seconds


@dataclass(frozen=True)
class Fetched:
    card: dict[str, Any]
    digest: str
    interface_url: str | None
    problem: str | None


# The runner chose the interface; it is checked again here against the card's own address.
def _fetched(data: bytes, card_url: str) -> Fetched:
    answer = json.loads(data)
    card, digest = answer.get("card"), answer.get("digest")
    if not isinstance(card, dict) or not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError("not a card")
    url, problem = answer.get("interface_url"), answer.get("problem")
    problem = problem[:MAX_PROBLEM] if isinstance(problem, str) else None
    if not isinstance(url, str):
        return Fetched(card, digest, None, problem or "the card names no JSON-RPC interface")
    try:
        url = server_url(url)
    except PolicyError:
        return Fetched(
            card, digest, None, "the card's JSON-RPC interface is not a url naos reaches"
        )
    if _origin(url) != _origin(card_url):
        return Fetched(card, digest, None, "the card's JSON-RPC interface is on another host")
    return Fetched(card, digest, url, problem)


def _keep(session: Session, name: str, fetched: Fetched, runner_id: str, now: int) -> CardView:
    agent = get_agent_row(session, name)
    held = session.get(A2aAgentCard, name) or A2aAgentCard(
        agent=name, card={}, digest="", runner_id=runner_id, fetched_at=now
    )
    held.card, held.digest = fetched.card, fetched.digest
    held.interface_url, held.problem = fetched.interface_url, fetched.problem
    held.runner_id, held.fetched_at = runner_id, now
    session.add(held)
    audit.record(
        session,
        "a2a_agent_card_fetched",
        actor="operator",
        runner_id=runner_id,
        name=name,
        digest=fetched.digest,
    )
    session.commit()
    session.refresh(held)
    return _card_view(agent, held, live=True)


async def fetch_card(db: Database, hub: ContentHub, name: str, now: int) -> CardView:
    """Asks a connected runner for the agent's card, else answers the card kept from before."""

    def asked() -> tuple[dict[str, Any], int, str]:
        with Session(db.engine) as session:
            frame, timeout = _asked(session, name, now)
            return frame, timeout, get_agent_row(session, name).card_url

    card_ask, timeout, card_url = await asyncio.to_thread(asked)
    frame = {"a2a_card": card_ask, "length": ANSWER_BYTES}
    failure = None
    for runner_id in hub.runners():
        try:
            answer = await hub.ask(runner_id, frame, min(timeout, MAX_SECONDS))
        except ContentUnavailableError as err:
            failure = f"runner {runner_id}: {err}"
            continue
        if not isinstance(answer, Piece):
            continue
        try:
            fetched = _fetched(answer.data, card_url)
        except (ValueError, TypeError, AttributeError):
            continue

        def keep(fetched: Fetched = fetched, runner_id: str = runner_id) -> CardView:
            with Session(db.engine) as session:
                return _keep(session, name, fetched, runner_id, now)

        return await asyncio.to_thread(keep)

    def kept() -> CardView:
        with Session(db.engine) as session:
            return kept_card(session, name).model_copy(update={"failure": failure})

    return await asyncio.to_thread(kept)


def pin_card(session: Session, name: str, digest: str, now: int) -> A2aAgent:
    """Pins the card the operator read: the digest names it, so a card fetched since is refused."""
    agent = get_agent_row(session, name)
    held = session.get(A2aAgentCard, name)
    if held is None:
        raise PolicyError(f"no card of {name} was fetched yet", code="a2a_card_missing")
    if held.digest != digest:
        raise PolicyError(f"the card of {name} changed since it was read", code="a2a_card_changed")
    if held.interface_url is None:
        raise PolicyError(
            f"the card of {name} names no interface naos can call", code="a2a_card_unusable"
        )
    agent.card_digest, agent.interface_url = held.digest, held.interface_url
    agent.pinned_at = agent.updated_at = now
    session.add(agent)
    audit.record(session, "a2a_agent_card_pinned", actor="operator", name=name, digest=digest)
    session.commit()
    session.refresh(agent)
    return agent


def check_agents(session: Session, document: dict[str, Any]) -> None:
    names = set(agent_names(document))
    known = set(session.exec(select(A2aAgent.name).where(col(A2aAgent.name).in_(names))).all())
    unknown = sorted(names - known)
    if unknown:
        raise PolicyError(f"a2a agent {unknown[0]} is not registered", code="a2a_agent_unknown")


def snapshot(session: Session, document: dict[str, Any]) -> dict[str, Any]:
    """The a2a document a Run holds: each remote agent's registry entry as it stands now."""
    check_agents(session, document)
    peers = []
    for peer in document["peers"]:
        if "agent" not in peer:
            peers.append(peer)
            continue
        agent = get_agent_row(session, peer["agent"])
        if agent.disabled_at is not None:
            raise PolicyError(f"a2a agent {agent.name} is disabled", code="a2a_agent_disabled")
        if agent.card_digest is None:
            raise PolicyError(
                f"a2a agent {agent.name} has no pinned card", code="a2a_agent_unpinned"
            )
        peers.append(
            {"name": peer["name"], "agent": agent.name}
            | {key: getattr(agent, key) for key in ENTRY}
        )
    return {**document, "peers": peers}


def credential_names(document: dict[str, Any] | None) -> set[str]:
    peers = (document or {}).get("peers", [])
    return {peer["credential"] for peer in peers if peer.get("credential")}
