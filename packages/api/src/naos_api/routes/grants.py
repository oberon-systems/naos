from typing import Annotated, Any, Self

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, Field

from naos_api import grants
from naos_api.auth import Requires
from naos_api.clock import NowDep
from naos_api.features import Feature
from naos_api.grants import Mode
from naos_api.models import GrantSettings, RunGrant
from naos_api.routes.deps import SessionDep
from naos_api.spec import StrictModel
from naos_api.users import Principal

GrantId = Annotated[str, Path(pattern=r"^grant_[0-9a-f]{32}$")]
Operator = Annotated[Principal, Depends(Requires(Feature.RUNS_OPERATE))]


class GrantRead(BaseModel):
    id: str
    run_id: str
    seq: int
    kind: str
    target: dict[str, Any]
    reason: str
    status: str
    code: str | None
    mode: str | None
    expires_at: int | None
    decided_by: str | None
    decided_at: int | None
    created_at: int
    updated_at: int

    @classmethod
    def of(cls, grant: RunGrant) -> Self:
        return cls.model_validate(grant, from_attributes=True)


class AllowIn(StrictModel):
    mode: Mode


class GrantSettingsIn(StrictModel):
    window_minutes: Annotated[int, Field(ge=1, le=grants.MAX_WINDOW, strict=True)]


class GrantSettingsRead(BaseModel):
    window_minutes: int
    updated_by: str | None
    updated_at: int | None

    @classmethod
    def of(cls, settings: GrantSettings) -> Self:
        held = settings.updated_by is not None
        return cls(
            window_minutes=settings.window_minutes,
            updated_by=settings.updated_by,
            updated_at=settings.updated_at if held else None,
        )


router = APIRouter()


@router.get("/runs/{run_id}/grants")
def list_grants(run_id: str, session: SessionDep, now: NowDep) -> list[GrantRead]:
    return [GrantRead.of(grant) for grant in grants.list_of(session, run_id, now)]


@router.post("/runs/{run_id}/grants/{grant_id}/allow")
def allow_grant(
    run_id: str,
    grant_id: GrantId,
    body: AllowIn,
    principal: Operator,
    session: SessionDep,
    now: NowDep,
) -> GrantRead:
    return GrantRead.of(grants.allow(session, run_id, grant_id, body.mode, principal.name, now))


@router.post("/runs/{run_id}/grants/{grant_id}/deny")
def deny_grant(
    run_id: str, grant_id: GrantId, principal: Operator, session: SessionDep, now: NowDep
) -> GrantRead:
    return GrantRead.of(grants.deny(session, run_id, grant_id, principal.name, now))


@router.post("/runs/{run_id}/grants/{grant_id}/revoke")
def revoke_grant(
    run_id: str, grant_id: GrantId, principal: Operator, session: SessionDep, now: NowDep
) -> GrantRead:
    return GrantRead.of(grants.revoke(session, run_id, grant_id, principal.name, now))


@router.get("/grant-settings")
def get_grant_settings(session: SessionDep) -> GrantSettingsRead:
    return GrantSettingsRead.of(grants.settings_of(session))


@router.put("/grant-settings")
def set_grant_settings(
    body: GrantSettingsIn,
    principal: Annotated[Principal, Depends(Requires(Feature.POLICIES_WRITE))],
    session: SessionDep,
    now: NowDep,
) -> GrantSettingsRead:
    return GrantSettingsRead.of(
        grants.set_window(session, body.window_minutes, principal.name, now)
    )
