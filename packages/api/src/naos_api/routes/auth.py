import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from naos_api import audit, credentials, users
from naos_api.auth import require_login
from naos_api.clock import NowDep
from naos_api.errors import LoginLockedError, LoginRefusedError
from naos_api.routes.deps import SessionDep
from naos_api.settings import get_settings
from naos_api.users import Principal

log = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])

Name = Annotated[str, Field(min_length=1, max_length=64)]
# argon2 hashes all it is given, so the bound keeps a refused login cheap.
Password = Annotated[str, Field(min_length=1, max_length=1024)]
LoginDep = Annotated[Principal, Depends(require_login)]


class LoginIn(BaseModel):
    name: Name
    password: Password


class PasswordIn(BaseModel):
    current: Password
    new: Password


class CredentialOut(BaseModel):
    credential: str
    key: str
    expires_at: int
    must_change: bool


class MeOut(BaseModel):
    id: str
    name: str
    features: list[str]
    must_change: bool


def _keys() -> tuple[dict[str, str], str]:
    settings = get_settings()
    if settings.master_kid is None or settings.master_kid not in settings.master_keys:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "operator credentials are off")
    return settings.master_keys, settings.master_kid


def _out(issued: credentials.Issued, must_change: bool) -> CredentialOut:
    return CredentialOut(
        credential=issued.credential,
        key=issued.key,
        expires_at=issued.expires_at,
        must_change=must_change,
    )


def _refuse(session: SessionDep, name: str) -> None:
    known = users.by_name(session, name)
    if known is None:
        log.warning("login refused for an unknown name")
        return
    reason = "disabled" if known.disabled_at is not None else "password"
    event_id = audit.record(session, "user_login_refused", actor="operator", reason=reason)
    audit.link(session, event_id, audit.Who(known.id, known.name))
    session.commit()


@router.post("/login")
def login(body: LoginIn, request: Request, session: SessionDep, now: NowDep) -> CredentialOut:
    keys, kid = _keys()
    attempts = request.app.state.attempts
    name = body.name.lower()
    if attempts.locked(name):
        raise LoginLockedError("too many failed logins for this name")
    user = users.authenticate(session, name, body.password)
    principal = None if user is None else users.principal_of(session, user.id)
    if principal is None:
        attempts.failed(name)
        _refuse(session, name)
        raise LoginRefusedError("the name or the password is wrong")
    attempts.clear(name)
    issued = credentials.issue(session, keys, kid, principal.user_id, now)
    audit.acting.set(principal.who)
    audit.record(session, "user_logged_in", actor="operator", expires_at=issued.expires_at)
    session.commit()
    return _out(issued, principal.must_change)


# A request signed with a live credential renews it, up to SESSION_SECONDS after its login.
@router.post("/credential")
def credential(
    request: Request, session: SessionDep, now: NowDep, principal: LoginDep
) -> CredentialOut:
    keys, kid = _keys()
    login_at = credentials.logged_in_at(request.headers.get("x-credential", ""))
    if login_at is None or login_at + credentials.SESSION_SECONDS <= now:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "log in again")
    issued = credentials.issue(session, keys, kid, principal.user_id, now, login_at)
    audit.record(
        session, "operator_credential_issued", actor="operator", expires_at=issued.expires_at
    )
    session.commit()
    return _out(issued, principal.must_change)


# Every other session of the user ends; the answer is a fresh login for this one.
@router.post("/password")
def password(
    body: PasswordIn, session: SessionDep, now: NowDep, principal: LoginDep
) -> CredentialOut:
    keys, kid = _keys()
    users.change_password(session, principal, body.current, body.new, now)
    issued = credentials.issue(session, keys, kid, principal.user_id, now)
    session.commit()
    return _out(issued, False)


@router.get("/me")
def me(principal: LoginDep) -> MeOut:
    return MeOut(
        id=principal.user_id,
        name=principal.name,
        features=sorted(principal.features),
        must_change=principal.must_change,
    )


@router.post("/logout", status_code=204)
def logout(session: SessionDep, now: NowDep, principal: LoginDep) -> Response:
    credentials.bump(session, principal.user_id, now)
    audit.record(session, "operator_logged_out", actor="operator")
    session.commit()
    return Response(status_code=204)
