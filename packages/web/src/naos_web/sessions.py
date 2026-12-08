import asyncio
import secrets
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

COOKIE = "naos_session"
# The api renews a credential up to 12 hours after its login, so no session outlives that.
LIFETIME = 12 * 3600
RENEW_BEFORE = 300
OPEN = ("/login", "/healthz", "/static/")
UNLOCKED = ("/password", "/logout")


@dataclass(frozen=True)
class Credential:
    credential: str
    key: str
    expires_at: int


@dataclass
class Session:
    id: str
    user_id: str
    name: str
    credential: Credential
    features: frozenset[str]
    must_change: bool
    started_at: int
    ended: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def ends_at(self) -> int:
        return self.started_at + LIFETIME


current: ContextVar[Session | None] = ContextVar("naos_session", default=None)


class Sessions:
    """The browser holds a random id only; the credential and its key stay in this process."""

    def __init__(self) -> None:
        self._held: dict[str, Session] = {}

    def start(
        self,
        me: dict[str, Any],
        credential: Credential,
        now: int,
    ) -> Session:
        for stale in [s for s in self._held.values() if s.started_at + LIFETIME <= now]:
            self.end(stale)
        session = Session(
            id=secrets.token_urlsafe(32),
            user_id=str(me["id"]),
            name=str(me["name"]),
            credential=credential,
            features=frozenset(me["features"]),
            must_change=bool(me["must_change"]),
            started_at=now,
        )
        self._held[session.id] = session
        return session

    def get(self, session_id: str | None, now: int) -> Session | None:
        session = self._held.get(session_id or "")
        if session is None:
            return None
        if session.ended or session.started_at + LIFETIME <= now:
            self.end(session)
            return None
        return session

    def end(self, session: Session) -> None:
        self._held.pop(session.id, None)


def can(feature: str) -> bool:
    session = current.get()
    return session is not None and feature in session.features


def who() -> Session | None:
    return current.get()


def safe_next(target: str | None) -> str:
    if not target or not target.startswith("/") or target.startswith(("//", "/\\")):
        return "/runs"
    path = urlsplit(target).path
    return "/runs" if path.startswith(("/login", "/logout", "/password")) else target


class Renewer(Protocol):
    async def renew(self, session: Session) -> None: ...


def _redirect(scope: Scope, location: str) -> list[Message]:
    headers = Headers(scope=scope)
    if headers.get("hx-request") == "true":
        status, extra = 200, [(b"hx-redirect", location.encode())]
    else:
        status, extra = 303, [(b"location", location.encode())]
    return [
        {"type": "http.response.start", "status": status, "headers": extra},
        {"type": "http.response.body", "body": b""},
    ]


def _here(scope: Scope) -> str:
    headers = Headers(scope=scope)
    if headers.get("hx-request") == "true":
        shown = urlsplit(headers.get("hx-current-url", ""))
        return shown.path + (f"?{shown.query}" if shown.query else "")
    if scope.get("method") != "GET":
        return "/runs"
    query = scope.get("query_string", b"").decode("latin-1")
    return str(scope["path"]) + (f"?{query}" if query else "")


def login_url(scope: Scope) -> str:
    return "/login?next=" + quote(safe_next(_here(scope)), safe="/")


class Gate:
    """Every page but the login acts as the user of its session, or sends the browser to log in."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or scope["path"].startswith(OPEN):
            await self.app(scope, receive, send)
            return
        sessions: Sessions = scope["app"].state.sessions
        now = int(time.time())
        session = sessions.get(_cookie(scope), now)
        if session is not None:
            await _fresh(scope["app"].state.api, session, now)
            if session.ended:
                sessions.end(session)
                session = None
        if session is None:
            await self._refuse(scope, send, login_url(scope))
            return
        if session.must_change and not scope["path"].startswith(UNLOCKED):
            await self._refuse(scope, send, "/password")
            return
        token = current.set(session)
        try:
            await self.app(scope, receive, self._watch(scope, send, session))
        finally:
            current.reset(token)
            if session.ended:
                sessions.end(session)

    @staticmethod
    async def _refuse(scope: Scope, send: Send, location: str) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008, "reason": "log in"})
            return
        for message in _redirect(scope, location):
            await send(message)

    # The api refusing the credential mid-request ends the session; the page then asks to log in.
    @staticmethod
    def _watch(scope: Scope, send: Send, session: Session) -> Send:
        if scope["type"] != "http":
            return send
        replaced = False

        async def sending(message: Message) -> None:
            nonlocal replaced
            if message["type"] == "http.response.start" and session.ended:
                replaced = True
                for answer in _redirect(scope, login_url(scope)):
                    await send(answer)
                return
            if not replaced:
                await send(message)

        return sending


def _cookie(scope: Scope) -> str | None:
    for part in Headers(scope=scope).get("cookie", "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE:
            return value
    return None


async def _fresh(api: Renewer, session: Session, now: int) -> None:
    if session.credential.expires_at - now >= RENEW_BEFORE:
        return
    async with session.lock:
        if session.credential.expires_at - int(time.time()) >= RENEW_BEFORE:
            return
        await api.renew(session)
