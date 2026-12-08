import hmac
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request, WebSocket, WebSocketException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.security.utils import get_authorization_scheme_param
from sqlmodel import Session
from starlette.datastructures import Headers
from starlette.types import Scope

from naos_api import audit, credentials, runners, users
from naos_api.clock import NowDep
from naos_api.db import get_session, get_socket_session
from naos_api.errors import FeatureRequiredError, PasswordChangeRequiredError
from naos_api.features import Feature
from naos_api.runners import RunnerPrincipal, hash_token
from naos_api.settings import get_settings
from naos_api.users import Principal

_bearer = HTTPBearer(auto_error=False)
BearerDep = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _matches(credentials: HTTPAuthorizationCredentials | None, expected: str | None) -> bool:
    return (
        credentials is not None
        and expected is not None
        and hmac.compare_digest(hash_token(credentials.credentials), expected)
    )


# Signed as sent: the raw path and query, the form every client has at hand.
def _target(scope: Scope) -> str:
    path: bytes = scope.get("raw_path") or scope["path"].encode()
    query: bytes = scope.get("query_string", b"")
    target = path + b"?" + query if query else path
    return target.decode("latin-1")


def _signed(headers: Headers) -> credentials.Signed | None:
    names = ("x-credential", "x-timestamp", "x-nonce", "x-signature")
    values = [headers.get(name) for name in names]
    if any(value is None for value in values):
        return None
    return credentials.Signed(*(str(value) for value in values))


def _verified(
    session: Session,
    app_state: Any,
    headers: Headers,
    method: str,
    target: str,
    body: bytes,
    now: int,
) -> Principal | None:
    signed = _signed(headers)
    settings = get_settings()
    user_id = (
        None
        if signed is None
        else credentials.verify(
            session, settings.master_keys, app_state.nonces, signed, method, target, body, now
        )
    )
    principal = None if user_id is None else users.principal_of(session, user_id)
    if principal is not None:
        audit.acting.set(principal.who)
    return principal


# Lets a user who must change the password through; only the auth routes take it.
async def require_login(
    request: Request, session: Annotated[Session, Depends(get_session)], now: NowDep
) -> Principal:
    body = await request.body()
    method, target = request.method, _target(request.scope)
    principal = _verified(session, request.app.state, request.headers, method, target, body, now)
    if principal is None:
        raise _unauthorized("operator request is not signed")
    return principal


async def require_principal(principal: Annotated[Principal, Depends(require_login)]) -> Principal:
    if principal.must_change:
        raise PasswordChangeRequiredError("the password must be changed first")
    return principal


class Requires:
    """A route that changes something names the feature it needs; a test checks each one does."""

    def __init__(self, feature: Feature) -> None:
        self.feature = feature

    async def __call__(
        self, principal: Annotated[Principal, Depends(require_principal)]
    ) -> Principal:
        if self.feature not in principal.features:
            raise FeatureRequiredError(f"{self.feature} is not granted to {principal.name}")
        return principal


async def require_operator_connection(
    websocket: WebSocket,
    session: Annotated[Session, Depends(get_socket_session)],
    now: NowDep,
) -> Principal:
    target = _target(websocket.scope)
    principal = _verified(session, websocket.app.state, websocket.headers, "GET", target, b"", now)
    if principal is None or principal.must_change:
        raise WebSocketException(status.WS_1008_POLICY_VIOLATION, "operator is not authorized")
    return principal


def require_runner_connection(
    websocket: WebSocket,
    runner_id: str,
    session: Annotated[Session, Depends(get_socket_session)],
    now: NowDep,
) -> RunnerPrincipal:
    scheme, token = get_authorization_scheme_param(websocket.headers.get("authorization"))
    principal = (
        runners.authenticate(session, token, now) if scheme.lower() == "bearer" and token else None
    )
    if principal is None or principal.runner_id != runner_id:
        raise WebSocketException(
            status.WS_1008_POLICY_VIOLATION, "runner credentials are not valid"
        )
    return principal


def _enrollment_hash() -> str | None:
    return get_settings().runner_enrollment_token_sha256


def require_enrollment(
    credentials: BearerDep, expected: Annotated[str | None, Depends(_enrollment_hash)]
) -> None:
    if not _matches(credentials, expected):
        raise _unauthorized("runner enrollment is not authorized")


def require_runner(
    runner_id: str,
    credentials: BearerDep,
    session: Annotated[Session, Depends(get_session)],
    now: NowDep,
) -> RunnerPrincipal:
    principal = (
        None if credentials is None else runners.authenticate(session, credentials.credentials, now)
    )
    if principal is None:
        raise _unauthorized("runner credentials are not valid")
    if principal.runner_id != runner_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="runner credentials do not belong to this runner",
        )
    return principal


class RequiresConnection:
    def __init__(self, feature: Feature) -> None:
        self.feature = feature

    async def __call__(
        self, principal: Annotated[Principal, Depends(require_operator_connection)]
    ) -> Principal:
        if self.feature not in principal.features:
            raise WebSocketException(status.WS_1008_POLICY_VIOLATION, "operator is not authorized")
        return principal
