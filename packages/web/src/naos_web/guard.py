from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# A framed page takes the operator's clicks as same-origin, and the UI frames nothing itself.
NO_FRAMES = [
    (b"x-frame-options", b"DENY"),
    (b"content-security-policy", b"frame-ancestors 'none'"),
]


def hostname(host: str) -> str:
    try:
        return (urlsplit(f"//{host}").hostname or "").lower()
    except ValueError:
        return ""


# A request carrying neither header is not from a browser, so no other origin can have sent it.
def same_origin(headers: Headers) -> bool:
    site = headers.get("sec-fetch-site")
    if site is not None:
        return site in ("same-origin", "none")
    origin = headers.get("origin")
    if origin is None:
        return True
    return urlsplit(origin).netloc.lower() == headers.get("host", "").lower()


class Guard:
    """The UI acts as the operator, so it serves its own hosts and its own origin only."""

    def __init__(self, app: ASGIApp, hosts: list[str]) -> None:
        self.app = app
        self.hosts = {host.lower() for host in hosts if "/" not in host}
        self.networks = [ip_network(host) for host in hosts if "/" in host]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            send = unframed(send)
        if scope["type"] in ("http", "websocket"):
            headers = Headers(scope=scope)
            if not self.answers(hostname(headers.get("host", ""))):
                await self.refuse(scope, receive, send, 400, "invalid host")
                return
            writes = scope["type"] == "websocket" or scope["method"] not in SAFE_METHODS
            if writes and not same_origin(headers):
                await self.refuse(scope, receive, send, 403, "cross-origin request refused")
                return
        await self.app(scope, receive, send)

    # A network takes an address only, so no name a foreign DNS server points at it gets in.
    def answers(self, host: str) -> bool:
        if "*" in self.hosts or host in self.hosts:
            return True
        try:
            address = ip_address(host)
        except ValueError:
            return False
        return any(address in network for network in self.networks)

    @staticmethod
    async def refuse(scope: Scope, receive: Receive, send: Send, code: int, reason: str) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008, "reason": reason})
            return
        await PlainTextResponse(reason, status_code=code)(scope, receive, send)


def unframed(send: Send) -> Send:
    async def sending(message: Message) -> None:
        if message["type"] == "http.response.start":
            message = {**message, "headers": [*message.get("headers", []), *NO_FRAMES]}
        await send(message)

    return sending
