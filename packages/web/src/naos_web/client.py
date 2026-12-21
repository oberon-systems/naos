import asyncio
import hashlib
import hmac
import json
import re
import secrets
import time
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
from httpx_ws import AsyncWebSocketSession, HTTPXWSException, WebSocketDisconnect, aconnect_ws

from naos_web.refusals import REFUSALS
from naos_web.sessions import Credential, Session, current

Row = dict[str, Any]
# Uvicorn drops a connection idle for 5 s; reusing one at that moment fails the request,
# so the pool lets connections go well before.
KEEPALIVE = httpx.Limits(keepalive_expiry=2.0)


# A browser frame is a JPEG of up to the 1 MiB the api relays.
MAX_MESSAGE = 2 * 1024 * 1024


# Text is the grid the viewer asks for, bytes are what it types.
async def _send(ws: AsyncWebSocketSession, outbox: "asyncio.Queue[bytes | str]") -> None:
    while True:
        frame = await outbox.get()
        if isinstance(frame, str):
            await ws.send_text(frame)
        else:
            await ws.send_bytes(frame)


class ApiError(Exception):
    """The api refused or never answered, so the page says so instead of inventing data."""

    def __init__(
        self, message: str, status: int | None = None, fields: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.fields = fields or {}


SEGMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")


# Ids come from the page's own path, so one carrying ?, # or / would point the user's credential
# at another api path; every segment is checked before a request is made.
def checked(path: str) -> None:
    if not all(SEGMENT.fullmatch(part) for part in path.split("/")[1:]):
        raise ApiError("the address names no valid id", 404)


def refusal_of(response: httpx.Response) -> str:
    try:
        body = response.json()
        code, error_id = body.get("error"), body.get("error_id")
    except (ValueError, AttributeError):
        return ""
    if not isinstance(error_id, str) or not error_id.isalnum() or code == "internal":
        return ""
    sentence = REFUSALS.get(code, "The api refused this.") if isinstance(code, str) else ""
    return f"{sentence} \u00b7 error {error_id[:32]}" if sentence else ""


# A validation error names each field it refused and why, never the input.
def detail_of(response: httpx.Response) -> str:
    try:
        body = response.json()
        detail = body.get("detail")
    except (ValueError, AttributeError):
        return ""
    error_id = body.get("error_id")
    if isinstance(error_id, str) and error_id.isalnum():
        return f" (error {error_id[:32]})"
    if isinstance(detail, list):
        # A validation error: its location and message, never the input it refused.
        found = [
            ".".join(str(part) for part in item.get("loc", ()) if part != "body")
            + f": {item.get('msg', '')}"
            for item in detail
            if isinstance(item, dict)
        ]
        return f": {'; '.join(found)}" if found else ""
    return ""


def invalid_fields(response: httpx.Response) -> dict[str, str]:
    """Why each field of a body was refused, never the input: an answer may echo a secret."""
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return {}
    found: dict[str, str] = {}
    for item in detail if isinstance(detail, list) else ():
        loc = item.get("loc") if isinstance(item, dict) else None
        if isinstance(loc, list) and len(loc) > 1 and loc[0] == "body":
            found.setdefault(str(loc[1]), str(item.get("msg", "")).removeprefix("Value error, "))
    return found


@dataclass(frozen=True)
class Dashboard:
    runs: list[Row]
    summary: Row
    runners: list[Row]


@dataclass(frozen=True)
class Choices:
    policies: list[Row]
    images: list[Row]
    runners: list[Row]


@dataclass(frozen=True)
class RunDetail:
    run: Row
    events: list[Row]
    runner: Row | None
    policies: dict[str, Row]
    images: list[Row]
    profile: Row | None
    runners: dict[str, str]
    merge: Row | None
    model: Row | None
    checkpoints: list[Row]
    grants: list[Row]


@dataclass(frozen=True)
class RunnerDetail:
    runner: Row
    runs: list[Row]
    events: list[Row]
    fleet: list[Row]


@dataclass(frozen=True)
class ProfileDetail:
    profile: Row
    runs: list[Row]
    events: list[Row]
    profiles: list[Row]
    policies: list[Row]


@dataclass(frozen=True)
class SecretDetail:
    secret: Row
    events: list[Row]
    secrets: list[Row]
    policies: list[Row]
    profiles: list[Row]


@dataclass(frozen=True)
class ImageDetail:
    image: Row
    runs: list[Row]
    events: list[Row]
    catalog: list[Row]
    profiles: list[Row]


def signed_headers(
    credential: Credential, method: str, target: str, body: bytes, now: int
) -> dict[str, str]:
    timestamp, nonce = str(now), secrets.token_hex(16)
    message = "\n".join(
        [method.upper(), target, timestamp, nonce, hashlib.sha256(body).hexdigest()]
    )
    signature = hmac.new(credential.key.encode(), message.encode(), hashlib.sha256).hexdigest()
    return {
        "X-Credential": credential.credential,
        "X-Timestamp": timestamp,
        "X-Nonce": nonce,
        "X-Signature": signature,
    }


class SessionAuth(httpx.Auth):
    """Signs every call as the user of the session the request runs in.

    A 401 means the api no longer takes the credential, so the session ends."""

    requires_request_body = True

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        session = current.get()
        if session is not None:
            target = request.url.raw_path.decode("ascii")
            request.headers.update(
                signed_headers(
                    session.credential, request.method, target, request.content, int(time.time())
                )
            )
        response = yield request
        if response.status_code == 401 and session is not None:
            session.ended = True


@dataclass(frozen=True)
class LoggedIn:
    credential: Credential
    must_change: bool


def _issued(response: httpx.Response) -> LoggedIn:
    body = response.json()
    credential = Credential(body["credential"], body["key"], int(body["expires_at"]))
    return LoggedIn(credential, bool(body["must_change"]))


class ApiClient:
    def __init__(
        self,
        api_url: str,
        timeout: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        base_url = f"{api_url.rstrip('/')}/api/v1"
        self._login_http = httpx.AsyncClient(
            base_url=base_url, timeout=timeout, limits=KEEPALIVE, transport=transport
        )
        self._http = httpx.AsyncClient(
            base_url=base_url,
            auth=SessionAuth(),
            timeout=timeout,
            limits=KEEPALIVE,
            transport=transport,
        )

    async def _auth(
        self, path: str, credential: Credential | None, body: Row | None = None
    ) -> httpx.Response:
        content = b"" if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if credential is not None:
            target = f"/api/v1{path}"
            headers |= signed_headers(credential, "POST", target, content, int(time.time()))
        try:
            response = await self._login_http.post(path, content=content, headers=headers)
            response.raise_for_status()
        except httpx.HTTPStatusError as err:
            status = err.response.status_code
            raise ApiError(
                refusal_of(err.response) or f"the api answered {status}", status
            ) from err
        except httpx.HTTPError as err:
            raise ApiError("the api did not answer") from err
        return response

    async def login(self, name: str, password: str) -> LoggedIn:
        return _issued(await self._auth("/auth/login", None, {"name": name, "password": password}))

    async def change_password(self, session: Session, current: str, new: str) -> None:
        body = {"current": current, "new": new}
        issued = _issued(await self._auth("/auth/password", session.credential, body))
        session.credential, session.must_change = issued.credential, issued.must_change

    # A transport failure keeps the session: the page then says the api is unreachable.
    async def renew(self, session: Session) -> None:
        try:
            issued = _issued(await self._auth("/auth/credential", session.credential))
        except ApiError as err:
            if err.status in (401, 403):
                session.ended = True
            return
        session.credential, session.must_change = issued.credential, issued.must_change
        try:
            me = await self.me(issued.credential)
        except ApiError:
            return
        session.name, session.features = str(me["name"]), frozenset(me["features"])

    async def me(self, credential: Credential) -> Row:
        target = "/api/v1/auth/me"
        headers = signed_headers(credential, "GET", target, b"", int(time.time()))
        try:
            response = await self._login_http.get("/auth/me", headers=headers)
            response.raise_for_status()
        except httpx.HTTPError as err:
            raise ApiError("the api did not answer who logged in") from err
        row: Row = response.json()
        return row

    async def logout(self, session: Session) -> None:
        await self._auth("/auth/logout", session.credential)

    async def aclose(self) -> None:
        await self._http.aclose()
        await self._login_http.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        checked(path)
        try:
            response = await self._http.request(method, path, **kwargs)
            response.raise_for_status()
        except httpx.HTTPStatusError as err:
            status = err.response.status_code
            raise ApiError(
                refusal_of(err.response) or f"the api answered {status}{detail_of(err.response)}",
                status,
                invalid_fields(err.response),
            ) from err
        except httpx.HTTPError as err:
            raise ApiError("the api did not answer") from err
        return response

    async def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        return (await self._request(method, path, **kwargs)).json()

    async def runs(
        self,
        state: str | None = None,
        limit: int = 50,
        runner: str | None = None,
        image: str | None = None,
        profile: str | None = None,
        policy: str | None = None,
    ) -> list[Row]:
        params: dict[str, Any] = {"limit": limit}
        if state is not None:
            params["state"] = state
        if runner is not None:
            params["runner"] = runner
        if image is not None:
            params["image"] = image
        if profile is not None:
            params["profile"] = profile
        if policy is not None:
            params["policy"] = policy
        rows: list[Row] = await self._call("GET", "/runs", params=params)
        return rows

    async def summary(self) -> Row:
        row: Row = await self._call("GET", "/runs/summary")
        return row

    async def runners(self) -> list[Row]:
        rows: list[Row] = await self._call("GET", "/runners", params={"limit": 100})
        return rows

    async def revoke_runner(self, runner_id: str) -> Row:
        row: Row = await self._call("POST", f"/runners/{runner_id}/revoke")
        return row

    async def drain_runner(self, runner_id: str) -> Row:
        row: Row = await self._call("POST", f"/runners/{runner_id}/drain")
        return row

    async def direct_console(self, runner_id: str) -> Row:
        row: Row = await self._call("GET", f"/runners/{runner_id}/direct-console")
        return row

    async def set_direct_console(
        self, runner_id: str, enabled: bool, address: str, port: int
    ) -> Row:
        body = {"enabled": enabled, "address": address, "port": port}
        row: Row = await self._call("PUT", f"/runners/{runner_id}/direct-console", json=body)
        return row

    # Newest first, so a short page is the latest of a runner that has run for months.
    async def events(self, runner_id: str, limit: int = 500) -> list[Row]:
        rows: list[Row] = await self._call(
            "GET", "/audit", params={"runner_id": runner_id, "limit": limit, "order": "desc"}
        )
        return rows

    async def trail(self, params: Row) -> list[Row]:
        rows: list[Row] = await self._call("GET", "/audit", params=params)
        return rows

    async def trail_summary(self) -> Row:
        row: Row = await self._call("GET", "/audit/summary")
        return row

    async def trail_event(self, event_id: str) -> Row:
        row: Row = await self._call("GET", f"/audit/{event_id}")
        return row

    async def run(self, run_id: str) -> Row:
        row: Row = await self._call("GET", f"/runs/{run_id}")
        return row

    async def run_a2a(self, run_id: str) -> Row:
        row: Row = await self._call("GET", f"/runs/{run_id}/a2a")
        return row

    async def run_events(self, run_id: str) -> list[Row]:
        rows: list[Row] = await self._call("GET", f"/runs/{run_id}/events")
        return rows

    async def run_gate(self, run_id: str, gate: str) -> Row:
        row: Row = await self._call("GET", f"/runs/{run_id}/gates/{gate}")
        return row

    async def gate_trail(
        self,
        run_id: str,
        events: tuple[str, ...],
        limit: int,
        decision: str | None = None,
        server: str | None = None,
    ) -> list[Row]:
        params = {"run_id": run_id, "event": list(events), "limit": limit, "order": "desc"}
        if decision is not None:
            params["decision"] = decision
        if server is not None:
            params["server"] = server
        rows: list[Row] = await self._call("GET", "/audit", params=params)
        return rows

    async def run_merge(self, run_id: str) -> Row:
        row: Row = await self._call("GET", f"/runs/{run_id}/merge")
        return row

    async def decide_merge(self, run_id: str, paths: list[str], resolutions: dict[str, str]) -> Row:
        body = {"paths": paths, "resolutions": resolutions}
        row: Row = await self._call("POST", f"/runs/{run_id}/merge", json=body)
        return row

    async def reject_merge(self, run_id: str) -> Row:
        row: Row = await self._call("POST", f"/runs/{run_id}/merge/reject")
        return row

    async def checkpoints(self, run_id: str) -> list[Row]:
        rows: list[Row] = await self._call("GET", f"/runs/{run_id}/checkpoints")
        return rows

    async def checkpoint(self, run_id: str, seq: int) -> Row:
        row: Row = await self._call("GET", f"/runs/{run_id}/checkpoints/{seq}")
        return row

    async def request_checkpoint(self, run_id: str) -> Row:
        row: Row = await self._call("POST", f"/runs/{run_id}/checkpoints")
        return row

    async def decide_checkpoint(
        self, run_id: str, seq: int, paths: list[str], resolutions: dict[str, str]
    ) -> Row:
        body = {"paths": paths, "resolutions": resolutions}
        row: Row = await self._call("POST", f"/runs/{run_id}/checkpoints/{seq}/merge", json=body)
        return row

    async def reject_checkpoint(self, run_id: str, seq: int) -> Row:
        row: Row = await self._call("POST", f"/runs/{run_id}/checkpoints/{seq}/reject")
        return row

    async def console_log(self, run_id: str) -> bytes:
        return (await self._request("GET", f"/runs/{run_id}/console")).content

    # The api ends the stream once the run is over; a refused attach is an ApiError.
    # Console output comes down as bytes, the size the viewer asked for goes up
    # and its answer comes back down as text.
    def attach(
        self, run_id: str, outbox: "asyncio.Queue[bytes | str] | None" = None
    ) -> AsyncIterator[bytes | str]:
        return self._socket(f"/runs/{run_id}/attach", outbox)

    # Frames of the Run's browser come down as bytes and its state as text; up go take,
    # release and the input of the operator who holds it.
    def browser(
        self, run_id: str, outbox: "asyncio.Queue[bytes | str]"
    ) -> AsyncIterator[bytes | str]:
        return self._socket(f"/runs/{run_id}/browser", outbox)

    # One entry's content: a range is asked for as text and comes back as bytes.
    def content(
        self, run_id: str, index: int, outbox: "asyncio.Queue[bytes | str]"
    ) -> AsyncIterator[bytes | str]:
        return self._socket(f"/runs/{run_id}/merge/entries/{index}/content", outbox)

    def checkpoint_content(
        self, run_id: str, seq: int, index: int, outbox: "asyncio.Queue[bytes | str]"
    ) -> AsyncIterator[bytes | str]:
        path = f"/runs/{run_id}/checkpoints/{seq}/entries/{index}/content"
        return self._socket(path, outbox)

    async def _socket(
        self, path: str, outbox: "asyncio.Queue[bytes | str] | None"
    ) -> AsyncIterator[bytes | str]:
        checked(path)
        try:
            async with aconnect_ws(
                path,
                self._http,
                max_message_size_bytes=MAX_MESSAGE,
                session_class=AsyncWebSocketSession,
            ) as ws:
                sender = asyncio.create_task(_send(ws, outbox)) if outbox is not None else None
                try:
                    while True:
                        frame = getattr(await ws.receive(), "data", None)
                        if isinstance(frame, (bytes, str)):
                            yield frame
                finally:
                    if sender is not None:
                        sender.cancel()
        except WebSocketDisconnect:
            return
        except (HTTPXWSException, httpx.HTTPError) as err:
            raise ApiError("the api refused the connection") from err

    async def mcp_servers(self) -> list[Row]:
        rows: list[Row] = await self._call("GET", "/mcp-servers")
        return rows

    async def mcp_server(self, name: str) -> Row:
        row: Row = await self._call("GET", f"/mcp-servers/{name}")
        return row

    async def server_tools(self, name: str) -> Row:
        row: Row = await self._call("GET", f"/mcp-servers/{name}/tools")
        return row

    async def register_server(self, body: Row) -> Row:
        row: Row = await self._call("POST", "/mcp-servers", json=body)
        return row

    async def patch_server(self, name: str, body: Row) -> Row:
        row: Row = await self._call("PATCH", f"/mcp-servers/{name}", json=body)
        return row

    async def switch_server(self, name: str, act: str) -> Row:
        row: Row = await self._call("POST", f"/mcp-servers/{name}/{act}")
        return row

    async def a2a_agents(self) -> list[Row]:
        rows: list[Row] = await self._call("GET", "/a2a-agents")
        return rows

    async def a2a_agent(self, name: str) -> Row:
        row: Row = await self._call("GET", f"/a2a-agents/{name}")
        return row

    async def register_agent(self, body: Row) -> Row:
        row: Row = await self._call("POST", "/a2a-agents", json=body)
        return row

    async def patch_agent(self, name: str, body: Row) -> Row:
        row: Row = await self._call("PATCH", f"/a2a-agents/{name}", json=body)
        return row

    async def switch_agent(self, name: str, act: str) -> Row:
        row: Row = await self._call("POST", f"/a2a-agents/{name}/{act}")
        return row

    async def agent_card(self, name: str) -> Row:
        row: Row = await self._call("GET", f"/a2a-agents/{name}/card")
        return row

    async def read_card(self, name: str) -> Row:
        row: Row = await self._call("POST", f"/a2a-agents/{name}/card")
        return row

    async def pin_card(self, name: str, digest: str) -> Row:
        row: Row = await self._call("POST", f"/a2a-agents/{name}/pin", json={"digest": digest})
        return row

    # An mcp policy names its servers only; what the registry holds for them rides beside it.
    async def _registered(self, policies: list[Row]) -> list[Row]:
        named = [policy for policy in policies if policy["kind"] == "mcp"]
        if named:
            registry = {row["name"]: row for row in await self.mcp_servers()}
            for policy in named:
                policy["registry"] = registry
        return policies

    async def policy(self, policy_id: str) -> Row:
        row: Row = await self._call("GET", f"/policies/{policy_id}")
        return (await self._registered([row]))[0]

    # A finished run may name a policy deleted since; that reads as no policy at all.
    async def kept_policy(self, policy_id: str) -> Row | None:
        try:
            return await self.policy(policy_id)
        except ApiError as err:
            if err.status == 404:
                return None
            raise

    async def create_run(self, spec: Row, idempotency_key: str) -> Row:
        row: Row = await self._call(
            "POST", "/runs", json=spec, headers={"Idempotency-Key": idempotency_key}
        )
        return row

    async def change_policy(self, run_id: str, body: Row) -> Row:
        row: Row = await self._call("POST", f"/runs/{run_id}/policies", json=body)
        return row

    async def stop_run(self, run_id: str) -> Row:
        row: Row = await self._call("POST", f"/runs/{run_id}/stop")
        return row

    async def suspend_run(self, run_id: str) -> Row:
        row: Row = await self._call("POST", f"/runs/{run_id}/suspend")
        return row

    async def resume_run(self, run_id: str) -> Row:
        row: Row = await self._call("POST", f"/runs/{run_id}/resume")
        return row

    async def delete_run(self, run_id: str) -> None:
        await self._request("DELETE", f"/runs/{run_id}")

    async def grants(self, run_id: str) -> list[Row]:
        rows: list[Row] = await self._call("GET", f"/runs/{run_id}/grants")
        return rows

    async def decide_grant(
        self, run_id: str, grant_id: str, action: str, mode: str | None = None
    ) -> Row:
        body = {"mode": mode} if action == "allow" else None
        path = f"/runs/{run_id}/grants/{grant_id}/{action}"
        row: Row = await self._call("POST", path, json=body)
        return row

    async def grant_settings(self) -> Row:
        row: Row = await self._call("GET", "/grant-settings")
        return row

    async def set_grant_window(self, minutes: int) -> Row:
        body = {"window_minutes": minutes}
        row: Row = await self._call("PUT", "/grant-settings", json=body)
        return row

    async def profiles(self, query: str | None = None, policy: str | None = None) -> list[Row]:
        params = {"q": query} if query else {}
        if policy is not None:
            params["policy"] = policy
        rows: list[Row] = await self._call("GET", "/profiles", params=params)
        return rows

    async def profile(self, profile_id: str) -> Row:
        row: Row = await self._call("GET", f"/profiles/{profile_id}")
        return row

    async def create_profile(self, name: str, spec: Row) -> Row:
        row: Row = await self._call("POST", "/profiles", json={"name": name, "spec": spec})
        return row

    async def update_profile(self, profile_id: str, spec: Row) -> Row:
        row: Row = await self._call("PUT", f"/profiles/{profile_id}", json={"spec": spec})
        return row

    async def sandbox_profiles(self) -> list[Row]:
        rows: list[Row] = await self._call("GET", "/sandbox-profiles")
        return rows

    async def sandbox_profile(self, profile_id: str) -> Row:
        row: Row = await self._call("GET", f"/sandbox-profiles/{profile_id}")
        return row

    async def create_sandbox_profile(self, name: str, spec: Row) -> Row:
        body = {"name": name, "spec": spec}
        row: Row = await self._call("POST", "/sandbox-profiles", json=body)
        return row

    async def update_sandbox_profile(self, profile_id: str, spec: Row) -> Row:
        row: Row = await self._call("PUT", f"/sandbox-profiles/{profile_id}", json={"spec": spec})
        return row

    async def delete_sandbox_profile(self, profile_id: str) -> None:
        await self._request("DELETE", f"/sandbox-profiles/{profile_id}")

    async def sandbox_branches(self) -> list[Row]:
        rows: list[Row] = await self._call("GET", "/sandbox-branches")
        return rows

    async def delete_sandbox_branch(self, runner_id: str, key: str) -> None:
        await self._request("DELETE", f"/sandbox-branches/{runner_id}/{key}")

    async def delete_image(self, image_id: str) -> None:
        await self._request("DELETE", f"/images/{image_id}")

    async def delete_policy(self, policy_id: str) -> None:
        await self._request("DELETE", f"/policies/{policy_id}")

    async def delete_profile(self, profile_id: str) -> None:
        await self._request("DELETE", f"/profiles/{profile_id}")

    async def profile_events(self, profile_id: str, limit: int = 500) -> list[Row]:
        rows: list[Row] = await self._call(
            "GET", "/audit", params={"profile_id": profile_id, "limit": limit, "order": "desc"}
        )
        return rows

    async def run_from_profile(
        self, profile_id: str, image: Row, runner: str | None, idempotency_key: str
    ) -> Row:
        row: Row = await self._call(
            "POST",
            f"/profiles/{profile_id}/runs",
            json={"image": image, "runner": runner},
            headers={"Idempotency-Key": idempotency_key},
        )
        return row

    async def policies(self, kind: str | None = None, query: str | None = None) -> list[Row]:
        params = {"kind": kind} if kind else {}
        if query:
            params["q"] = query
        rows: list[Row] = await self._call("GET", "/policies", params=params)
        return await self._registered(rows)

    # The api answers 201 for a new policy and 200 for the one an equivalent document holds.
    async def create_policy(
        self, kind: str, document: Row, name: str | None = None
    ) -> tuple[Row, bool]:
        body = {"kind": kind, "document": document} | ({"name": name} if name else {})
        response = await self._request("POST", "/policies", json=body)
        row: Row = response.json()
        return row, response.status_code == 201

    async def secret(self, name: str) -> Row | None:
        try:
            row: Row = await self._call("GET", f"/secrets/{name}")
        except ApiError as err:
            if err.status == 404:
                return None
            raise
        return row

    async def secrets(
        self, state: str | None = None, used: bool | None = None, query: str | None = None
    ) -> list[Row]:
        params: dict[str, Any] = {"state": state} if state else {}
        if used is not None:
            params["used"] = used
        if query:
            params["q"] = query
        rows: list[Row] = await self._call("GET", "/secrets", params=params)
        return rows

    # A value goes up in these two bodies and nowhere else; no answer carries it back.
    async def create_secret(
        self, name: str, value: str, expires_at: int | None, mount: str | None
    ) -> Row:
        body = {"name": name, "value": value, "expires_at": expires_at, "mount": mount}
        row: Row = await self._call("POST", "/secrets", json=body)
        return row

    async def rotate_secret(self, name: str, value: str) -> Row:
        row: Row = await self._call("POST", f"/secrets/{name}/rotate", json={"value": value})
        return row

    async def set_secret_expiry(self, name: str, expires_at: int | None) -> Row:
        row: Row = await self._call("PATCH", f"/secrets/{name}", json={"expires_at": expires_at})
        return row

    async def set_secret_mount(self, name: str, mount: str | None) -> Row:
        row: Row = await self._call("PUT", f"/secrets/{name}/mount", json={"mount": mount})
        return row

    async def delete_secret(self, name: str) -> None:
        await self._request("DELETE", f"/secrets/{name}")

    async def secret_events(self, name: str, limit: int = 500) -> list[Row]:
        rows: list[Row] = await self._call(
            "GET", "/audit", params={"secret": name, "limit": limit, "order": "desc"}
        )
        return rows

    async def secret_detail(self, name: str) -> SecretDetail:
        secret, events, secrets, policies, profiles = await asyncio.gather(
            self.secret(name),
            self.secret_events(name),
            self.secrets(),
            self.policies(),
            self.profiles(),
        )
        if secret is None:
            raise ApiError(f"the api knows no secret {name}", 404)
        return SecretDetail(secret, events, secrets, policies, profiles)

    async def images(self) -> list[Row]:
        rows: list[Row] = await self._call("GET", "/images")
        return rows

    async def image_events(self, image_id: str, limit: int = 500) -> list[Row]:
        rows: list[Row] = await self._call(
            "GET", "/audit", params={"image_id": image_id, "limit": limit, "order": "desc"}
        )
        return rows

    async def register_image(self, body: Row) -> Row:
        row: Row = await self._call("POST", "/images", json=body)
        return row

    # One page, three independent reads: fetch them together rather than in turn.
    async def dashboard(self, state: str | None = None) -> Dashboard:
        runs, summary, runners = await asyncio.gather(
            self.runs(state), self.summary(), self.runners()
        )
        return Dashboard(runs=runs, summary=summary, runners=runners)

    async def runner(self, runner_id: str) -> RunnerDetail:
        runners, runs, events = await asyncio.gather(
            self.runners(), self.runs(limit=100, runner=runner_id), self.events(runner_id)
        )
        found = next((row for row in runners if row["id"] == runner_id), None)
        if found is None:
            raise ApiError(f"the api knows no runner {runner_id}")
        return RunnerDetail(runner=found, runs=runs, events=events, fleet=runners)

    async def image(self, image_id: str) -> ImageDetail:
        catalog, runs, events, profiles = await asyncio.gather(
            self.images(),
            self.runs(limit=100, image=image_id),
            self.image_events(image_id),
            self.profiles(),
        )
        found = next((row for row in catalog if row["id"] == image_id), None)
        if found is None:
            raise ApiError(f"the api knows no image {image_id}")
        return ImageDetail(found, runs, events, catalog, profiles)

    async def profile_detail(self, profile_id: str) -> ProfileDetail:
        profile, runs, events, profiles, policies = await asyncio.gather(
            self.profile(profile_id),
            self.runs(limit=100, profile=profile_id),
            self.profile_events(profile_id),
            self.profiles(),
            self.policies(),
        )
        return ProfileDetail(profile, runs, events, profiles, policies)

    # A Run outlives the profile it was copied from, so a deleted one is no profile.
    async def _source_profile(self, profile_id: str | None) -> Row | None:
        if not profile_id:
            return None
        try:
            return await self.profile(profile_id)
        except ApiError as err:
            if err.status == 404:
                return None
            raise

    # Only a Run whose diff was collected has a merge to read.
    async def _collected(self, run: Row) -> Row | None:
        return await self.run_merge(run["id"]) if run["merge"] else None

    # Only a Run that was started can have taken a checkpoint.
    async def _checkpoints(self, run: Row) -> list[Row]:
        return await self.checkpoints(run["id"]) if run["started_at"] is not None else []

    # Only a Run given a model policy has a budget to read.
    async def _spent(self, run: Row) -> Row | None:
        return await self.run_gate(run["id"], "model") if run["spec"]["model"]["policy"] else None

    # The policies are the ones the spec names, so the card shows what this Run was given.
    async def run_detail(self, run_id: str) -> RunDetail:
        run = await self.run(run_id)
        spec = run["spec"]
        kinds = ("mounts", "network", "mcp", "model")
        named = [spec[kind]["policy"] for kind in kinds if spec[kind]["policy"]]
        (
            (events, runners, images, policies, merge, model),
            checkpoints,
            grants,
        ) = await asyncio.gather(
            asyncio.gather(
                self.run_events(run_id),
                self.runners(),
                self.images(),
                asyncio.gather(*(self.kept_policy(policy_id) for policy_id in named)),
                self._collected(run),
                self._spent(run),
            ),
            self._checkpoints(run),
            self.grants(run_id),
        )
        profile = await self._source_profile(run.get("profile_id"))
        holder = run["runner"]["id"] if run["runner"] else spec.get("runner")
        return RunDetail(
            run=run,
            events=events,
            runner=next((row for row in runners if row["id"] == holder), None),
            policies={policy["kind"]: policy for policy in policies if policy},
            images=images,
            profile=profile,
            runners={row["id"]: row["name"] for row in runners},
            merge=merge,
            model=model,
            checkpoints=checkpoints,
            grants=grants,
        )

    async def choices(self) -> Choices:
        policies, images, runners = await asyncio.gather(
            self.policies(), self.images(), self.runners()
        )
        agents = [image for image in images if "agent" in (image.get("tags") or ["agent"])]
        return Choices(policies=policies, images=agents, runners=runners)

    async def users(self) -> list[Row]:
        rows: list[Row] = await self._call("GET", "/users")
        return rows

    async def user(self, user_id: str) -> Row:
        row: Row = await self._call("GET", f"/users/{user_id}")
        return row

    async def create_user(self, name: str, password: str) -> Row:
        body = {"name": name, "password": password}
        row: Row = await self._call("POST", "/users", json=body)
        return row

    async def rename_user(self, user_id: str, name: str) -> Row:
        row: Row = await self._call("PATCH", f"/users/{user_id}", json={"name": name})
        return row

    async def reset_password(self, user_id: str, password: str) -> Row:
        body = {"password": password}
        row: Row = await self._call("POST", f"/users/{user_id}/password", json=body)
        return row

    async def switch_user(self, user_id: str, act: str) -> Row:
        row: Row = await self._call("POST", f"/users/{user_id}/{act}")
        return row

    async def delete_user(self, user_id: str) -> None:
        await self._request("DELETE", f"/users/{user_id}")

    async def groups(self) -> list[Row]:
        rows: list[Row] = await self._call("GET", "/groups")
        return rows

    async def group(self, group_id: str) -> Row:
        row: Row = await self._call("GET", f"/groups/{group_id}")
        return row

    async def features(self) -> list[str]:
        names: list[str] = await self._call("GET", "/features")
        return names

    async def create_group(self, name: str, features: list[str]) -> Row:
        body = {"name": name, "features": features}
        row: Row = await self._call("POST", "/groups", json=body)
        return row

    async def change_group(self, group_id: str, name: str, features: list[str]) -> Row:
        body = {"name": name, "features": features}
        row: Row = await self._call("PATCH", f"/groups/{group_id}", json=body)
        return row

    async def delete_group(self, group_id: str) -> None:
        await self._request("DELETE", f"/groups/{group_id}")

    async def add_member(self, group_id: str, user_id: str) -> Row:
        row: Row = await self._call("PUT", f"/groups/{group_id}/members/{user_id}")
        return row

    async def remove_member(self, group_id: str, user_id: str) -> Row:
        row: Row = await self._call("DELETE", f"/groups/{group_id}/members/{user_id}")
        return row
