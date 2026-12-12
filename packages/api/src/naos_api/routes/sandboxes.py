from typing import Annotated, Self

from fastapi import APIRouter, Depends, Path, Query, Response
from pydantic import BaseModel

from naos_api import sandboxes
from naos_api.auth import Requires
from naos_api.features import Feature
from naos_api.models import MAX_INT, SandboxBranch, SandboxProfile
from naos_api.routes.deps import SessionDep
from naos_api.sandboxes import SandboxSpec, SandboxSpecIn
from naos_api.spec import PolicyName, StrictModel


class SandboxProfileCreate(StrictModel):
    name: PolicyName
    spec: SandboxSpecIn


class SandboxProfileUpdate(StrictModel):
    spec: SandboxSpecIn


class SandboxProfileRead(BaseModel):
    id: str
    name: str
    spec: SandboxSpec
    digest: str
    # The script the recipe digest names, so a reader sees what a branch ran.
    recipe: str | None
    policies: list[str]
    created_at: int
    updated_at: int


class SandboxBranchRead(BaseModel):
    runner_id: str
    key: str
    profile_id: str | None
    profile_name: str
    image_id: str
    image_digest: str
    recipe_digest: str | None
    status: str
    size_bytes: int | None
    exit_code: int | None
    log_tail: str | None
    built_at: int | None
    used_at: int | None
    created_at: int
    updated_at: int

    @classmethod
    def of(cls, branch: SandboxBranch) -> Self:
        return cls.model_validate(branch, from_attributes=True)


class SandboxRecipeRead(BaseModel):
    digest: str
    script: str
    created_at: int


def _read(session: SessionDep, profiles: list[SandboxProfile]) -> list[SandboxProfileRead]:
    naming = sandboxes.policies_naming(session, [profile.name for profile in profiles])
    read = []
    for profile in profiles:
        spec = SandboxSpec.model_validate(profile.spec)
        recipe = sandboxes.get_recipe(session, spec.recipe).script if spec.recipe else None
        read.append(
            SandboxProfileRead(
                id=profile.id,
                name=profile.name,
                spec=spec,
                digest=profile.digest,
                recipe=recipe,
                policies=naming[profile.name],
                created_at=profile.created_at,
                updated_at=profile.updated_at,
            )
        )
    return read


router = APIRouter()
WRITE = [Depends(Requires(Feature.PROFILES_WRITE))]
RecipeDigest = Annotated[str, Path(pattern=r"^sha256:[0-9a-f]{64}$")]
BranchKey = Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")]


@router.get("/sandbox-profiles")
def list_sandbox_profiles(
    session: SessionDep,
    q: Annotated[str | None, Query(max_length=128)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    offset: Annotated[int, Query(ge=0, le=MAX_INT)] = 0,
) -> list[SandboxProfileRead]:
    return _read(session, list(sandboxes.list_profiles(session, q, limit, offset)))


@router.post("/sandbox-profiles", status_code=201, dependencies=WRITE)
def create_sandbox_profile(
    body: SandboxProfileCreate, session: SessionDep, response: Response
) -> SandboxProfileRead:
    profile, created = sandboxes.create_profile(session, body.name, body.spec)
    if not created:
        response.status_code = 200
    return _read(session, [profile])[0]


@router.get("/sandbox-profiles/{profile_id}")
def get_sandbox_profile(profile_id: str, session: SessionDep) -> SandboxProfileRead:
    return _read(session, [sandboxes.get_profile(session, profile_id)])[0]


@router.put("/sandbox-profiles/{profile_id}", dependencies=WRITE)
def update_sandbox_profile(
    profile_id: str, body: SandboxProfileUpdate, session: SessionDep
) -> SandboxProfileRead:
    return _read(session, [sandboxes.update_profile(session, profile_id, body.spec)])[0]


@router.delete("/sandbox-profiles/{profile_id}", status_code=204, dependencies=WRITE)
def delete_sandbox_profile(profile_id: str, session: SessionDep) -> None:
    sandboxes.delete_profile(session, profile_id)


@router.get("/sandbox-recipes/{digest}")
def get_sandbox_recipe(digest: RecipeDigest, session: SessionDep) -> SandboxRecipeRead:
    recipe = sandboxes.get_recipe(session, digest)
    return SandboxRecipeRead(
        digest=recipe.digest, script=recipe.script, created_at=recipe.created_at
    )


@router.get("/sandbox-branches")
def list_sandbox_branches(
    session: SessionDep,
    runner: Annotated[str | None, Query(max_length=64)] = None,
    profile: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    offset: Annotated[int, Query(ge=0, le=MAX_INT)] = 0,
) -> list[SandboxBranchRead]:
    page = sandboxes.list_branches(session, runner, profile, limit, offset)
    return [SandboxBranchRead.of(branch) for branch in page]


@router.delete(
    "/sandbox-branches/{runner_id}/{key}",
    status_code=204,
    dependencies=[Depends(Requires(Feature.RUNNERS_MANAGE))],
)
def delete_sandbox_branch(runner_id: str, key: BranchKey, session: SessionDep) -> None:
    sandboxes.delete_branch(session, runner_id, key)
