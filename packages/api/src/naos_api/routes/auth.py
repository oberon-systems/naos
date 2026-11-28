from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security.utils import get_authorization_scheme_param
from pydantic import BaseModel

from naos_api import audit, credentials
from naos_api.auth import operator_login, require_principal
from naos_api.clock import NowDep
from naos_api.routes.deps import SessionDep
from naos_api.settings import get_settings

router = APIRouter(prefix="/auth", tags=["auth"])


class CredentialOut(BaseModel):
    credential: str
    key: str
    expires_at: int


# The operator token logs in; a request signed with a live credential renews it, up to
# SESSION_SECONDS after the token login it descends from. Answers that login's time.
async def _logged_in(request: Request, session: SessionDep, now: NowDep) -> int:
    scheme, token = get_authorization_scheme_param(request.headers.get("authorization"))
    if scheme.lower() == "bearer":
        if not operator_login(token):
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                "operator is not authorized",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return now
    await require_principal(request, session, now)
    login_at = credentials.logged_in_at(request.headers.get("x-credential", ""))
    if login_at is None or login_at + credentials.SESSION_SECONDS <= now:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "log in with the operator token again")
    return login_at


@router.post("/credential")
def credential(
    session: SessionDep, now: NowDep, login_at: Annotated[int, Depends(_logged_in)]
) -> CredentialOut:
    settings = get_settings()
    if settings.master_kid is None or settings.master_kid not in settings.master_keys:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "operator credentials are off")
    issued = credentials.issue(session, settings.master_keys, settings.master_kid, now, login_at)
    audit.record(
        session, "operator_credential_issued", actor="operator", expires_at=issued.expires_at
    )
    session.commit()
    return CredentialOut(credential=issued.credential, key=issued.key, expires_at=issued.expires_at)


@router.post("/logout", status_code=204, dependencies=[Depends(require_principal)])
def logout(session: SessionDep, now: NowDep) -> Response:
    credentials.bump(session, now)
    audit.record(session, "operator_logged_out", actor="operator")
    session.commit()
    return Response(status_code=204)
