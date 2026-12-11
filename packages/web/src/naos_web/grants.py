from dataclasses import dataclass
from typing import Any, Literal

from naos_web.format import DASH, ago, clock, coarse
from naos_web.refusals import REFUSALS

Row = dict[str, Any]
Action = Literal["allow", "deny", "revoke"]
Mode = Literal["once", "timed", "run"]
MODES: tuple[Mode, ...] = ("once", "timed", "run")
MAX_WINDOW = 1440

KIND_TONES = {"network": "blue", "mcp": "violet", "shell": "green"}
STATUS_TONES = {
    "pending": "amber",
    "allowed": "green",
    "denied": "red",
    "revoked": "red",
    "used": "grey",
    "expired": "grey",
    "refused": "grey",
}
HINTS = {
    "network": "Opens one host to http_request. Allow once lets exactly one call through.",
    "shell": "Adds one capability to the shell allow list of this Run.",
    "mcp": (
        "Attaches the registered server to this Run. Its credential stays with naos: the agent "
        "never sees it."
    ),
}
BANNER = (
    "Allowing one widens this Run only, its policies stay as they are. The reason is the agent's "
    "own words: judge the request by what it asks for."
)
ACTIVE_NOTE = (
    "A grant sits after the Run's own rules: a deny there still wins. Revoking takes effect at "
    "the runner's next heartbeat."
)
WINDOW_NOTE = (
    "How long a grant allowed for a time lasts. An agent asks for a host, a shell capability or "
    "an MCP server; you answer once, for this window or for the whole Run."
)


@dataclass(frozen=True)
class Request:
    id: str
    seq: int
    kind: str
    tone: str
    target: str
    asked: str
    reason: str
    hint: str


@dataclass(frozen=True)
class Held:
    id: str
    seq: int
    kind: str
    tone: str
    target: str
    term: str
    by: str


@dataclass(frozen=True)
class Past:
    seq: int
    kind: str
    tone: str
    target: str
    status: str
    status_tone: str
    note: str


@dataclass(frozen=True)
class Grants:
    run_id: str
    started: bool
    waiting: list[Request]
    active: list[Held]
    history: list[Past]
    window: int
    banner: str
    note: str
    active_note: str
    error: str


def target(grant: Row) -> str:
    found = grant.get("target") or {}
    if grant["kind"] == "network" and found:
        return f"{found['protocol']}://{found['host']}"
    if grant["kind"] == "mcp" and found:
        tool = found.get("tool")
        return f"{found['server']} · {tool if tool and tool != '*' else 'every tool'}"
    if grant["kind"] == "shell" and found:
        return str(found["capability"])
    return DASH


def term(grant: Row, now: int) -> str:
    if grant["mode"] == "run":
        return "for this Run"
    if grant["mode"] == "once":
        return "once · not used yet"
    until = grant.get("expires_at") or now
    return f"{coarse(max(until - now, 0))} left · until {clock(until)}"


def _note(grant: Row, now: int) -> str:
    status = grant["status"]
    if status == "refused":
        return REFUSALS.get(grant.get("code") or "", REFUSALS["refused"])
    if status == "used":
        return f"once · {ago(grant['updated_at'], now)}"
    if status == "expired":
        return f"ran out {ago(grant['updated_at'], now)}"
    by = grant.get("decided_by")
    when = ago(grant.get("decided_at") or grant["updated_at"], now)
    return f"by {by} · {when}" if by else when


def _status(grant: Row) -> str:
    code = grant.get("code")
    return f"refused · {code}" if grant["status"] == "refused" and code else grant["status"]


def _active(grant: Row, now: int) -> bool:
    if grant["status"] != "allowed":
        return False
    return grant.get("expires_at") is None or grant["expires_at"] > now


def pending(rows: list[Row]) -> int:
    return sum(1 for row in rows if row["status"] == "pending")


def label(rows: list[Row]) -> str | None:
    if not rows:
        return None
    waiting = pending(rows)
    return f"Grants · {waiting}" if waiting else "Grants"


def grants(run: Row, rows: list[Row], settings: Row, now: int, error: str = "") -> Grants:
    newest = sorted(rows, key=lambda row: row["seq"], reverse=True)
    waiting = [
        Request(
            id=row["id"],
            seq=row["seq"],
            kind=row["kind"],
            tone=KIND_TONES.get(row["kind"], "grey"),
            target=target(row),
            asked=f"asked {ago(row['created_at'], now)}",
            reason=row["reason"],
            hint=HINTS.get(row["kind"], ""),
        )
        for row in reversed(newest)
        if row["status"] == "pending"
    ]
    active = [
        Held(
            id=row["id"],
            seq=row["seq"],
            kind=row["kind"],
            tone=KIND_TONES.get(row["kind"], "grey"),
            target=target(row),
            term=term(row, now),
            by=row.get("decided_by") or "",
        )
        for row in newest
        if _active(row, now)
    ]
    history = [
        Past(
            seq=row["seq"],
            kind=row["kind"],
            tone=KIND_TONES.get(row["kind"], "grey"),
            target=target(row),
            status=_status(row),
            status_tone=STATUS_TONES.get(row["status"], "grey"),
            note=_note(row, now),
        )
        for row in newest
        if row["status"] != "pending" and not _active(row, now)
    ]
    count = len(waiting)
    if count:
        banner = f"{count} request{'s' if count > 1 else ''} wait for your answer"
    else:
        banner = "No request waits for your answer"
    return Grants(
        run_id=run["id"],
        started=run["status"] == "STARTED",
        waiting=waiting,
        active=active,
        history=history,
        window=int(settings["window_minutes"]),
        banner=banner,
        note=BANNER,
        active_note=ACTIVE_NOTE,
        error=error,
    )


@dataclass(frozen=True)
class Window:
    minutes: int | str
    most: int
    changed: str
    note: str
    error: str


def window(settings: Row, now: int, error: str = "", typed: str | None = None) -> Window:
    by = settings.get("updated_by")
    changed = f"changed by {by} · {ago(settings['updated_at'], now)}" if by else "the default"
    shown = settings["window_minutes"] if typed is None else typed
    return Window(shown, MAX_WINDOW, changed, WINDOW_NOTE, error)


def refused(err: Exception) -> str:
    text = str(err)
    return f"{text[:1].upper()}{text[1:]}." if isinstance(err, ValueError) else text


def minutes(value: str | None) -> int:
    try:
        found = int(value or "")
    except ValueError:
        found = 0
    if not 1 <= found <= MAX_WINDOW:
        raise ValueError(f"a window is 1 to {MAX_WINDOW} minutes")
    return found
