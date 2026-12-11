from typing import Annotated, Self

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, StrictBool, StrictInt

from naos_api import direct_consoles
from naos_api.auth import Requires
from naos_api.clock import NowDep
from naos_api.features import Feature
from naos_api.models import RunnerDirectConsole
from naos_api.routes.deps import SessionDep
from naos_api.spec import StrictModel
from naos_api.users import Principal

# A host name, an IPv4 or an IPv6 address, as naos-cli dials it.
Address = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.:-]{0,252}$")]
Port = Annotated[StrictInt, Field(ge=1024, le=65535)]


class DirectConsoleIn(StrictModel):
    enabled: StrictBool
    address: Address
    port: Port


class DirectConsoleRead(BaseModel):
    runner_id: str
    enabled: bool
    address: str | None
    port: int | None
    fingerprint: str | None
    updated_at: int | None

    @classmethod
    def of(cls, runner_id: str, row: RunnerDirectConsole | None) -> Self:
        if row is None:
            return cls(
                runner_id=runner_id,
                enabled=False,
                address=None,
                port=None,
                fingerprint=None,
                updated_at=None,
            )
        return cls(
            runner_id=runner_id,
            enabled=row.enabled,
            address=row.address,
            port=row.port,
            fingerprint=row.fingerprint,
            updated_at=row.updated_at,
        )


# The ticket is shown once: only its hash is kept, and the runner takes it once.
class DirectAttachOut(BaseModel):
    address: str
    port: int
    fingerprint: str
    ticket: str
    expires_at: int


router = APIRouter()


@router.get("/runners/{runner_id}/direct-console")
def read_direct_console(runner_id: str, session: SessionDep) -> DirectConsoleRead:
    return DirectConsoleRead.of(runner_id, direct_consoles.setting(session, runner_id))


@router.put("/runners/{runner_id}/direct-console")
def set_direct_console(
    runner_id: str,
    body: DirectConsoleIn,
    session: SessionDep,
    now: NowDep,
    _: Annotated[Principal, Depends(Requires(Feature.RUNNERS_MANAGE))],
) -> DirectConsoleRead:
    row = direct_consoles.configure(session, runner_id, body.enabled, body.address, body.port, now)
    return DirectConsoleRead.of(runner_id, row)


@router.post("/runs/{run_id}/attach/direct")
def attach_direct(
    run_id: str,
    request: Request,
    session: SessionDep,
    now: NowDep,
    principal: Annotated[Principal, Depends(Requires(Feature.RUNS_OPERATE))],
) -> DirectAttachOut:
    credential = request.headers.get("x-credential", "")
    issued = direct_consoles.issue(session, run_id, principal.who, credential, now)
    return DirectAttachOut(
        address=issued.address,
        port=issued.port,
        fingerprint=issued.fingerprint,
        ticket=issued.ticket,
        expires_at=issued.expires_at,
    )
