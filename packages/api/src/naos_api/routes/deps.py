import logging
import re
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlmodel import Session
from starlette.exceptions import HTTPException

from naos_api.db import get_session
from naos_api.errors import DomainError
from naos_api.settings import get_settings

log = logging.getLogger(__name__)
CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _lease_ttl() -> int:
    return get_settings().lease_ttl_seconds


def _token_ttl() -> int:
    return get_settings().runner_token_ttl_seconds


def _credential_ttl() -> int:
    return get_settings().run_credential_ttl_seconds


def _console_limit() -> int:
    return get_settings().console_limit_bytes


def _mount_roots() -> list[str]:
    return get_settings().allowed_mount_roots


SessionDep = Annotated[Session, Depends(get_session)]
LeaseTtlDep = Annotated[int, Depends(_lease_ttl)]
TokenTtlDep = Annotated[int, Depends(_token_ttl)]
CredentialTtlDep = Annotated[int, Depends(_credential_ttl)]
ConsoleLimitDep = Annotated[int, Depends(_console_limit)]
MountRootsDep = Annotated[list[str], Depends(_mount_roots)]
IdempotencyKey = Annotated[str, Header(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]


# The answer names a code the clients word themselves and an id the log holds with the text.
def domain_error_handler(_: Request, exc: Exception) -> JSONResponse:
    code, status = (exc.code, exc.status) if isinstance(exc, DomainError) else ("refused", 400)
    return refused(code, status, str(exc))


def refused(
    code: str, status: int, text: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    error_id = uuid4().hex
    log.info("refused %s %s: %s", error_id, code, text)
    return JSONResponse({"error": code, "error_id": error_id}, status_code=status, headers=headers)


# naos raises these with a code for detail; the framework's own, such as an unknown path, get one.
def http_error_handler(_: Request, exc: Exception) -> JSONResponse:
    status = exc.status_code if isinstance(exc, HTTPException) else 400
    detail = str(getattr(exc, "detail", ""))
    code = detail if CODE.fullmatch(detail) else f"http_{status}"
    headers = getattr(exc, "headers", None)
    return refused(code, status, detail, dict(headers) if headers else None)


# The answer names an id the log holds with the real error, never the error's own text.
def internal_error_handler(_: Request, exc: Exception) -> JSONResponse:
    error_id = uuid4().hex
    log.error("internal error %s", error_id, exc_info=exc)
    return JSONResponse({"error": "internal", "error_id": error_id}, status_code=500)


# FastAPI's own 422 echoes every failing field's input, and for a secret that is its value.
def validation_error_handler(_: Request, exc: Exception) -> JSONResponse:
    errors = exc.errors() if isinstance(exc, RequestValidationError) else []
    detail = [
        {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]} for error in errors
    ]
    return JSONResponse({"detail": detail}, status_code=422)
