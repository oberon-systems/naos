import logging
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlmodel import Session

from naos_api.db import get_session
from naos_api.errors import (
    ConsoleFullError,
    IdempotencyConflictError,
    ImageBusyError,
    ImageConflictError,
    InvalidTransitionError,
    LeaseError,
    MergeError,
    NotFoundError,
    PolicyBusyError,
    PolicyError,
    PolicyNameError,
    ProfileBusyError,
    ProfileConflictError,
    RefusalError,
    SecretBusyError,
    SecretConflictError,
    SecretKeyError,
    ServerConflictError,
)
from naos_api.settings import get_settings

log = logging.getLogger(__name__)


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

_ERROR_STATUS: dict[type[Exception], int] = {
    NotFoundError: 404,
    InvalidTransitionError: 409,
    IdempotencyConflictError: 409,
    LeaseError: 409,
    ImageBusyError: 409,
    ImageConflictError: 409,
    SecretConflictError: 409,
    SecretKeyError: 503,
    SecretBusyError: 409,
    ServerConflictError: 409,
    ProfileConflictError: 409,
    ProfileBusyError: 409,
    PolicyNameError: 409,
    PolicyBusyError: 409,
    PolicyError: 422,
    MergeError: 422,
    ConsoleFullError: 413,
}


def domain_error_handler(_: Request, exc: Exception) -> JSONResponse:
    if isinstance(exc, RefusalError):
        error_id = uuid4().hex
        log.info("refused %s %s: %s", error_id, exc.code, exc)
        return JSONResponse({"error": exc.code, "error_id": error_id}, status_code=exc.status)
    return JSONResponse({"detail": str(exc)}, status_code=_ERROR_STATUS.get(type(exc), 400))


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
