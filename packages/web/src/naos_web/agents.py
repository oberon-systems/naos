import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from naos_web import format
from naos_web.client import Row
from naos_web.new_run import FormError, short
from naos_web.pages import STATUS_TONE, Summary, TileValue, Tone
from naos_web.rows import Fact
from naos_web.servers import PolicyRef, RunRef, plain, plain_note, policy_label, secret_state

State = Literal["all", "pinned", "not-pinned", "disabled", "unused"]
Auth = Literal["bearer", "header"]
DEFAULT_TIMEOUT = "30"
DEFAULT_CALLS = "60"
DEFAULT_KIB = "64"
ENTRY = (
    "card_url",
    "credential",
    "auth",
    "header",
    "timeout_seconds",
    "max_calls_per_minute",
    "max_input_bytes",
)


def _plural(count: int, word: str, words: str = "") -> str:
    return f"{count} {word}" if count == 1 else f"{count} {words or word + 's'}"


def _stamp(at: int) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M")


def digest(value: str | None) -> str:
    if not value:
        return format.DASH
    hexes = value.removeprefix("sha256:")
    return f"sha256:{hexes[:4]}\u2026{hexes[-4:]}"


def _unused(agent: Row) -> bool:
    return not agent["policies"] and not agent["runs"]


def changed(agent: Row, card: Row | None) -> bool:
    read = (card or {}).get("digest")
    return bool(agent.get("card_digest") and read and read != agent["card_digest"])


def _matches(agent: Row, needle: str, names: dict[str, str]) -> bool:
    words = [agent["name"], agent["card_url"], agent.get("credential") or ""]
    words += agent["policies"] + [names.get(policy_id, "") for policy_id in agent["policies"]]
    return any(needle in word.lower() for word in words)


def pick(agents: list[Row], state: State, query: str, names: dict[str, str]) -> list[Row]:
    shown = {
        "all": agents,
        "pinned": [agent for agent in agents if agent.get("card_digest")],
        "not-pinned": [agent for agent in agents if not agent.get("card_digest")],
        "disabled": [agent for agent in agents if agent.get("disabled_at")],
        "unused": [agent for agent in agents if _unused(agent)],
    }[state]
    needle = query.strip().lower()
    return [agent for agent in shown if _matches(agent, needle, names)] if needle else shown


def shelf(agents: list[Row]) -> Summary:
    pinned = sum(bool(agent.get("card_digest")) for agent in agents)
    disabled = sum(bool(agent.get("disabled_at")) for agent in agents)
    policies = {policy_id for agent in agents for policy_id in agent["policies"]}
    runs = {run["run_id"] for agent in agents for run in agent["runs"]}
    return Summary(
        subtitle=(
            f"{_plural(len(agents), 'agent')} \u00b7 {pinned} pinned \u00b7 "
            f"named by {_plural(len(policies), 'policy', 'policies')} \u00b7 "
            f"held by {_plural(len(runs), 'run')}"
        ),
        values={
            "agents": TileValue(
                str(len(agents)), f"{pinned} pinned \u00b7 {len(agents) - pinned} not yet"
            ),
            "enabled": TileValue(
                str(len(agents) - disabled),
                f"{disabled} disabled" if disabled else "none disabled",
            ),
            "named": TileValue(str(len(policies)), "a2a policies with a peer on one"),
            "held": TileValue(str(len(runs)), "open Runs with a copy"),
        },
    )


def _pill(agent: Row, card: Row | None) -> tuple[str, Tone]:
    if agent.get("disabled_at"):
        return "DISABLED", "red"
    if not agent.get("card_digest"):
        return "NOT PINNED", "grey"
    return ("CARD CHANGED", "amber") if changed(agent, card) else ("PINNED", "green")


def _card_note(agent: Row, card: Row | None, now: int) -> str:
    pinned = agent.get("pinned_at")
    if agent.get("disabled_at"):
        return f"since {format.coarse(max(now - agent['disabled_at'], 0))}"
    if changed(agent, card) and pinned and card and card.get("fetched_at"):
        return f"pinned {format.ago(pinned, now)} \u00b7 read {format.ago(card['fetched_at'], now)}"
    if pinned:
        return f"{digest(agent['card_digest'])} \u00b7 {format.ago(pinned, now)}"
    return "card read" if card and card.get("digest") else "no card read yet"


def _auth_line(agent: Row) -> str:
    return str(agent["header"]) if agent["auth"] == "header" else "Bearer"


def _skills(card: Row | None) -> list[str]:
    skills = ((card or {}).get("card") or {}).get("skills") or []
    return [
        str(skill.get("id") or skill.get("name")) for skill in skills if isinstance(skill, dict)
    ]


def _url_note(agent: Row, card: Row | None) -> str:
    if agent.get("disabled_at"):
        return "new Runs naming it are refused"
    if not agent.get("card_digest"):
        return "calls refused until the card is pinned"
    if changed(agent, card):
        return "calls refused until pinned again"
    skills = _plural(len(_skills(card)), "skill")
    return f"JSON-RPC at {agent['interface_url']} \u00b7 {skills}"


def _statuses(runs: list[Row]) -> str:
    counts: dict[str, int] = {}
    for run in runs:
        counts[run["status"].lower()] = counts.get(run["status"].lower(), 0) + 1
    return " \u00b7 ".join(f"{count} {status}" for status, count in counts.items())


def _run(run: Row, line: str = "", note: str = "") -> RunRef:
    return RunRef(run["run_id"], run["seq"], run["status"], STATUS_TONE[run["status"]], line, note)


def _kib(size: int) -> str:
    return f"{size // 1024} KiB"


@dataclass(frozen=True)
class AgentRow:
    name: str
    id: str
    tone: Tone
    pill: str
    pill_tone: Tone
    card_note: str
    url: str
    url_note: str
    credential: str
    credential_note: str
    limits: str
    limits_note: str
    policies: list[PolicyRef]
    policies_note: str
    runs: list[RunRef]
    runs_note: str


def _tone(agent: Row, card: Row | None) -> Tone:
    if agent.get("disabled_at"):
        return "red"
    if not agent.get("card_digest") or _unused(agent):
        return "faint"
    return "amber" if changed(agent, card) else "green"


def _credential_note(agent: Row, secrets: dict[str, Row], now: int) -> str:
    credential = agent.get("credential")
    if not credential:
        return "calls go without a header"
    return f"{_auth_line(agent)} \u00b7 {secret_state(secrets.get(credential), now)}"


def _policies_note(agent: Row) -> str:
    if not agent["policies"]:
        return "no policy yet"
    count = _plural(len(agent["policies"]), "policy", "policies")
    return f"{count} \u00b7 cannot start a Run" if agent.get("disabled_at") else count


def agent_rows(
    agents: list[Row],
    cards: dict[str, Row],
    policies: dict[str, Row],
    secrets: dict[str, Row],
    now: int,
) -> list[AgentRow]:
    names = {policy_id: policy.get("name") or "" for policy_id, policy in policies.items()}
    rows = []
    for agent in agents:
        card = cards.get(agent["name"])
        pill, pill_tone = _pill(agent, card)
        rows.append(
            AgentRow(
                name=agent["name"],
                id=short(agent["id"]),
                tone=_tone(agent, card),
                pill=pill,
                pill_tone=pill_tone,
                card_note=_card_note(agent, card, now),
                url=agent["card_url"],
                url_note=_url_note(agent, card),
                credential=agent.get("credential") or "",
                credential_note=_credential_note(agent, secrets, now),
                limits=f"{agent['timeout_seconds']}s \u00b7 {agent['max_calls_per_minute']}/min",
                limits_note=f"timeout \u00b7 calls \u00b7 {_kib(agent['max_input_bytes'])} in",
                policies=[
                    PolicyRef(policy_id, policy_label(policy_id, names))
                    for policy_id in agent["policies"]
                ],
                policies_note=_policies_note(agent),
                runs=[_run(run) for run in agent["runs"]],
                runs_note=_statuses(agent["runs"]) if agent["runs"] else "none open",
            )
        )
    return rows


@dataclass(frozen=True)
class CardView:
    facts: list[Fact]
    skills: list[str]
    digest: str
    pinnable: bool
    changed: bool
    problem: str
    failure: str
    text: str


def _card_title(document: Row) -> str:
    name = str(document.get("name") or format.DASH)
    return f"{name} \u00b7 v{document['version']}" if document.get("version") else name


def card_view(agent: Row, card: Row | None, now: int) -> CardView:
    card = card or {}
    document = card.get("card") or {}
    read = card.get("digest")
    facts = []
    if document:
        facts.append(Fact("Agent", _card_title(document)))
    facts.append(Fact("Interface", card.get("interface_url") or format.DASH, mono=True))
    pinned = agent.get("card_digest")
    pinned_at = agent.get("pinned_at")
    facts.append(
        Fact(
            "Pinned",
            f"{digest(pinned)} \u00b7 {format.ago(pinned_at, now)}"
            if pinned and pinned_at
            else "not yet",
        )
    )
    if read and card.get("fetched_at"):
        verdict = "matches" if read == pinned else ("differs" if pinned else "not pinned")
        runner = card.get("runner_id") or "a runner"
        facts.append(
            Fact(
                "Read",
                f"{digest(read)} \u00b7 {format.ago(card['fetched_at'], now)} \u00b7 "
                f"runner {runner} \u00b7 {verdict}",
            )
        )
    else:
        facts.append(Fact("Read", "never \u00b7 Read card asks a runner for it"))
    usable = bool(read and card.get("interface_url"))
    return CardView(
        facts=facts,
        skills=_skills(card),
        digest=read or "",
        pinnable=usable and read != pinned,
        changed=bool(pinned and read and read != pinned),
        problem=card.get("problem") or "",
        failure=card.get("failure") or "",
        text=json.dumps(document, indent=2, sort_keys=True) if document else "",
    )


@dataclass(frozen=True)
class AgentDetail:
    name: str
    id: str
    disabled: bool
    tone: Tone
    pill: str
    pill_tone: Tone
    digest: str
    state: str
    meta: list[str]
    entry: list[Fact]
    credential: str
    credential_note: str
    policies: list[PolicyRef]
    runs: list[RunRef]
    card: CardView
    plain: bool = False
    plain_note: str = ""


def _peer_line(policy: Row, name: str) -> str:
    peers = [peer for peer in policy["document"]["peers"] if peer.get("agent") == name]
    others = len(policy["document"]["peers"]) - len(peers)
    line = " \u00b7 ".join(f"peer {peer['name']}" for peer in peers)
    tasks = f"max {_plural(policy['document']['max_tasks'], 'task')}"
    return f"{line} \u00b7 {tasks}" + (
        f" \u00b7 with {_plural(others, 'other peer')}" if others else ""
    )


def _named(agent: Row, policies: dict[str, Row], names: dict[str, str]) -> list[PolicyRef]:
    refs = []
    for policy_id in agent["policies"]:
        policy = policies.get(policy_id)
        line = _peer_line(policy, agent["name"]) if policy else ""
        refs.append(PolicyRef(policy_id, policy_label(policy_id, names), line=line))
    return refs


def _held(agent: Row) -> list[RunRef]:
    return [
        _run(run, "current entry", "as the registry holds it")
        if run["current"]
        else _run(run, "an older entry", "copied before an edit or a pin")
        for run in agent["runs"]
    ]


def _updated(agent: Row, change: Row | None) -> str:
    if agent["updated_at"] == agent["created_at"]:
        return "never"
    fields = change["data"]["fields"] if change else []
    note = f" \u00b7 {', '.join(field.removesuffix('_seconds') for field in fields)} changed"
    return _stamp(agent["updated_at"]) + (note if fields else "")


def _state(agent: Row, card: Row | None) -> str:
    if not agent.get("card_digest"):
        return "a2a agent \u00b7 not pinned"
    return (
        "a2a agent \u00b7 read differs from pinned"
        if changed(agent, card)
        else "a2a agent \u00b7 pinned"
    )


def agent_detail(
    agent: Row,
    card: Row | None,
    policies: dict[str, Row],
    secrets: dict[str, Row],
    change: Row | None,
    now: int,
) -> AgentDetail:
    names = {policy_id: policy.get("name") or "" for policy_id, policy in policies.items()}
    pill, pill_tone = _pill(agent, card)
    if pill in ("PINNED", "NOT PINNED"):
        pill, pill_tone = "ENABLED", "green"
    runs = _plural(len(agent["runs"]), "run")
    policies_count = _plural(len(agent["policies"]), "policy", "policies")
    reach = (
        "calls refused until pinned again"
        if changed(agent, card)
        else f"peer {agent['name']} in a2a__peers"
    )
    entry = [
        Fact("Card url", agent["card_url"], mono=True),
        Fact("Timeout", f"{agent['timeout_seconds']} s per call"),
        Fact(
            "Calls per minute", f"{agent['max_calls_per_minute']} \u00b7 card reads and task calls"
        ),
        Fact("Message limit", f"{_kib(agent['max_input_bytes'])} per message"),
        Fact("Registered", f"{_stamp(agent['created_at'])} \u00b7 by operator"),
        Fact("Updated", _updated(agent, change)),
    ]
    if agent.get("disabled_at"):
        entry.append(Fact("Disabled", _stamp(agent["disabled_at"])))
    return AgentDetail(
        name=agent["name"],
        id=agent["id"],
        disabled=bool(agent.get("disabled_at")),
        tone=_tone(agent, card),
        pill=pill,
        pill_tone=pill_tone,
        digest=digest(
            card.get("digest") if card and changed(agent, card) else agent.get("card_digest")
        ),
        state=_state(agent, card),
        meta=[
            f"registered {format.ago(agent['created_at'], now)}",
            agent["id"],
            f"{policies_count} \u00b7 {runs} open \u00b7 {reach}",
        ],
        entry=entry,
        credential=agent.get("credential") or "",
        credential_note=_credential_note(agent, secrets, now),
        policies=_named(agent, policies, names),
        runs=_held(agent),
        card=card_view(agent, card, now),
        plain=plain(agent["card_url"]),
        plain_note=plain_note(agent["card_url"]),
    )


@dataclass(frozen=True)
class AgentForm:
    name: str = ""
    card_url: str = ""
    credential: str = ""
    auth: Auth = "bearer"
    header: str = ""
    timeout: str = DEFAULT_TIMEOUT
    calls: str = DEFAULT_CALLS
    kib: str = DEFAULT_KIB

    def body(self) -> Row:
        return {
            "name": self.name,
            "card_url": self.card_url,
            "credential": self.credential or None,
            "auth": self.auth,
            "header": (self.header or None) if self.auth == "header" else None,
            "timeout_seconds": _whole(self.timeout, "timeout"),
            "max_calls_per_minute": _whole(self.calls, "calls per minute"),
            "max_input_bytes": _whole(self.kib, "message limit") * 1024,
        }

    # Only what changed goes up, so the audit names the fields the operator touched.
    def patch(self, agent: Row) -> Row:
        body = self.body()
        return {key: body[key] for key in ENTRY if body[key] != agent.get(key)}


def _whole(value: str, label: str) -> int:
    value = value.strip()
    if not (value.isascii() and value.isdigit()) or len(value) > 18:
        raise FormError(f"{label} must be a whole number")
    return int(value)


def read_form(fields: dict[str, str]) -> AgentForm:
    return AgentForm(
        name=fields.get("name", "").strip(),
        card_url=fields.get("card_url", "").strip(),
        credential=fields.get("credential", "").strip(),
        auth="header" if fields.get("auth") == "header" else "bearer",
        header=fields.get("header", "").strip(),
        timeout=fields.get("timeout", DEFAULT_TIMEOUT).strip(),
        calls=fields.get("calls", DEFAULT_CALLS).strip(),
        kib=fields.get("kib", DEFAULT_KIB).strip(),
    )


def from_agent(agent: Row) -> AgentForm:
    return AgentForm(
        name=agent["name"],
        card_url=agent["card_url"],
        credential=agent.get("credential") or "",
        auth=agent["auth"],
        header=agent.get("header") or "",
        timeout=str(agent["timeout_seconds"]),
        calls=str(agent["max_calls_per_minute"]),
        kib=str(agent["max_input_bytes"] // 1024),
    )


@dataclass(frozen=True)
class Disable:
    pending: list[RunRef]
    started: list[RunRef]
    policies: list[PolicyRef]


def disable(agent: Row, policies: dict[str, Row]) -> Disable:
    names = {policy_id: policy.get("name") or "" for policy_id, policy in policies.items()}
    return Disable(
        pending=[
            _run(run, "loses peer " + agent["name"])
            for run in agent["runs"]
            if run["status"] == "PENDING"
        ],
        started=[
            _run(run, "keeps its entry") for run in agent["runs"] if run["status"] != "PENDING"
        ],
        policies=[
            PolicyRef(policy_id, policy_label(policy_id, names), short(policy_id))
            for policy_id in agent["policies"]
        ],
    )


# What an a2a policy may name: enabled agents, each with what a Run would be refused for.
def choices(agents: list[Row]) -> dict[str, str]:
    return {
        agent["name"]: "card pinned" if agent.get("card_digest") else "card not pinned yet"
        for agent in agents
        if not agent.get("disabled_at")
    }
