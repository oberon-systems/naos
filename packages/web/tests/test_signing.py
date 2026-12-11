import asyncio
import hashlib
import hmac
import time
from contextlib import suppress

import httpx
import uvicorn

from naos_web.client import KEEPALIVE, ApiClient, ApiError
from naos_web.sessions import RENEW_BEFORE, Credential, Sessions, _fresh, current

KEY = "b" * 64
ME = {"id": "usr_4e1f09", "name": "admin", "features": ["runs.start"], "must_change": False}


def held(expires_at: int = 4102444800) -> Credential:
    return Credential("k1.usr_4e1f09.0.4102444800." + "a" * 32, KEY, expires_at)


def test_every_call_is_signed_with_the_credential_of_the_session() -> None:
    seen: list[dict[str, str]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.headers))
        return httpx.Response(200, json=[])

    async def scenario() -> None:
        api = ApiClient("http://api.example.com", 5.0, transport=httpx.MockTransport(answer))
        current.set(Sessions().start(ME, held(), int(time.time())))
        await api._request("GET", "/runs", params={"state": "active"})
        await api.aclose()

    asyncio.run(scenario())

    last = seen[-1]
    assert "authorization" not in last
    assert last["x-credential"] == held().credential
    message = "\n".join(
        [
            "GET",
            "/api/v1/runs?state=active",
            last["x-timestamp"],
            last["x-nonce"],
            hashlib.sha256(b"").hexdigest(),
        ]
    )
    expected = hmac.new(KEY.encode(), message.encode(), hashlib.sha256).hexdigest()
    assert last["x-signature"] == expected


def refused(request: httpx.Request) -> httpx.Response:
    return httpx.Response(401, json={"detail": "operator request is not signed"})


def test_a_call_without_a_session_is_not_signed() -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return refused(request)

    async def scenario() -> None:
        api = ApiClient("http://api.example.com", 5.0, transport=httpx.MockTransport(answer))
        current.set(None)
        with suppress(ApiError):
            await api._request("GET", "/runs")
        await api.aclose()

    asyncio.run(scenario())

    assert "x-credential" not in seen[0].headers


def test_a_refused_credential_ends_the_session() -> None:
    async def scenario() -> bool:
        api = ApiClient("http://api.example.com", 5.0, transport=httpx.MockTransport(refused))
        session = Sessions().start(ME, held(), int(time.time()))
        current.set(session)
        with suppress(ApiError):
            await api._request("GET", "/runs")
        await api.aclose()
        return session.ended

    assert asyncio.run(scenario())


def test_a_credential_about_to_expire_is_renewed_with_its_features() -> None:
    renewals: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/credential":
            renewals.append(request.headers["x-credential"])
            body = {"credential": "renewed", "key": KEY, "expires_at": 4102444800}
            return httpx.Response(200, json=body | {"must_change": False})
        return httpx.Response(200, json=ME | {"name": "admin-ops", "features": []})

    async def scenario() -> tuple[str, str, frozenset[str]]:
        api = ApiClient("http://api.example.com", 5.0, transport=httpx.MockTransport(answer))
        now = int(time.time())
        session = Sessions().start(ME, held(now + RENEW_BEFORE - 1), now)
        await _fresh(api, session, now)
        await _fresh(api, session, now)
        await api.aclose()
        return session.credential.credential, session.name, session.features

    assert asyncio.run(scenario()) == ("renewed", "admin-ops", frozenset())
    assert renewals == [held().credential]


def test_a_renewal_the_api_refuses_ends_the_session() -> None:
    async def scenario() -> bool:
        api = ApiClient("http://api.example.com", 5.0, transport=httpx.MockTransport(refused))
        now = int(time.time())
        session = Sessions().start(ME, held(now), now)
        await _fresh(api, session, now)
        await api.aclose()
        return session.ended

    assert asyncio.run(scenario())


def test_the_pool_lets_a_connection_go_before_uvicorn_drops_it() -> None:
    api = ApiClient("http://api.example.com", 5.0)

    assert KEEPALIVE.keepalive_expiry is not None
    assert KEEPALIVE.keepalive_expiry < uvicorn.Config(app="x").timeout_keep_alive
    for http in (api._http, api._login_http):
        transport = http._transport
        assert isinstance(transport, httpx.AsyncHTTPTransport)
        assert transport._pool._keepalive_expiry == KEEPALIVE.keepalive_expiry
    asyncio.run(api.aclose())
