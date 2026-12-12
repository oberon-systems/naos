import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import Field, StrictInt
from sqlmodel import Session, col, delete, func, or_, select, update

from naos_api import audit
from naos_api.a2a import sandbox_names
from naos_api.clock import now_ts
from naos_api.errors import NotFoundError, PolicyError, ProfileBusyError, ProfileConflictError
from naos_api.images.agents import SANDBOX
from naos_api.images.service import check_image, check_tagged, consoles_of
from naos_api.models import Policy, SandboxBranch, SandboxProfile, SandboxRecipe
from naos_api.spec import (
    Digest,
    ImageRef,
    PolicyKind,
    PolicyRef,
    RuntimeSpec,
    StrictModel,
    digest_of,
)

RECIPE_BYTES = 64 * 1024
LOG_TAIL = 8192
BranchStatus = Literal["building", "ready", "failed"]


class SandboxLimits(StrictModel):
    job_timeout_seconds: Annotated[StrictInt, Field(ge=1, le=86400)] = 3600
    max_jobs: Annotated[StrictInt, Field(ge=1, le=16)] = 4
    output_bytes: Annotated[StrictInt, Field(ge=1024, le=1 << 20)] = 256 * 1024


# The build network is what the recipe reaches while it prepares a branch, the run network
# what the sandbox reaches while a Run uses it.
class SandboxNetwork(StrictModel):
    build: PolicyRef = PolicyRef()
    run: PolicyRef = PolicyRef()


class SandboxSpec(StrictModel):
    image: ImageRef
    recipe: Digest | None = None
    runtime: RuntimeSpec
    network: SandboxNetwork = SandboxNetwork()
    limits: SandboxLimits = SandboxLimits()


class SandboxSpecIn(StrictModel):
    image: ImageRef
    recipe: Annotated[str, Field(max_length=RECIPE_BYTES)] | None = None
    runtime: RuntimeSpec
    network: SandboxNetwork = SandboxNetwork()
    limits: SandboxLimits = SandboxLimits()


@dataclass(frozen=True)
class BranchReport:
    profile_id: str | None
    profile_name: str
    image_id: str
    image_digest: str
    recipe_digest: str | None
    status: BranchStatus
    size_bytes: int | None = None
    exit_code: int | None = None
    log_tail: str | None = None
    built_at: int | None = None
    used_at: int | None = None


def recipe_digest(script: str) -> str:
    return f"sha256:{hashlib.sha256(script.encode()).hexdigest()}"


def get_recipe(session: Session, digest: str) -> SandboxRecipe:
    recipe = session.get(SandboxRecipe, digest)
    if recipe is None:
        raise NotFoundError(f"recipe {digest} does not exist", code="sandbox_recipe_not_found")
    return recipe


def _store_recipe(session: Session, script: str | None) -> str | None:
    if script is None or not script.strip():
        return None
    if len(script.encode()) > RECIPE_BYTES:
        raise PolicyError(
            f"a recipe holds at most {RECIPE_BYTES} bytes", code="sandbox_recipe_too_large"
        )
    digest = recipe_digest(script)
    if session.get(SandboxRecipe, digest) is None:
        session.add(SandboxRecipe(digest=digest, script=script))
    return digest


def _check(session: Session, spec: SandboxSpec) -> None:
    check_image(session, spec.image)
    check_tagged(session, spec.image.id, SANDBOX, "sandbox_image_not_sandbox")
    for policy_id in (spec.network.build.policy, spec.network.run.policy):
        if policy_id is None:
            continue
        locked = select(Policy).where(col(Policy.id) == policy_id).with_for_update(key_share=True)
        policy = session.exec(locked).first()
        if policy is None or policy.kind != PolicyKind.NETWORK:
            raise PolicyError(f"network policy {policy_id} does not exist", code="policy_not_found")


def _spec(session: Session, spec: SandboxSpecIn) -> SandboxSpec:
    return SandboxSpec(
        image=spec.image,
        recipe=_store_recipe(session, spec.recipe),
        runtime=spec.runtime,
        network=spec.network,
        limits=spec.limits,
    )


def get_profile(session: Session, profile_id: str) -> SandboxProfile:
    profile = session.get(SandboxProfile, profile_id)
    if profile is None:
        raise NotFoundError(
            f"sandbox profile {profile_id} does not exist", code="sandbox_profile_not_found"
        )
    return profile


def profile_by_name(session: Session, name: str, lock: bool = False) -> SandboxProfile | None:
    statement = select(SandboxProfile).where(col(SandboxProfile.name) == name)
    if lock:
        statement = statement.with_for_update(key_share=True)
    return session.exec(statement).first()


def list_profiles(
    session: Session, query: str | None = None, limit: int = 100, offset: int = 0
) -> Sequence[SandboxProfile]:
    statement = select(SandboxProfile)
    if query:
        needle = query.lower()
        statement = statement.where(
            or_(
                func.lower(col(SandboxProfile.name)).contains(needle),
                func.lower(col(SandboxProfile.id)).contains(needle),
            )
        )
    statement = statement.order_by(col(SandboxProfile.name)).offset(offset).limit(limit)
    return session.exec(statement).all()


def _a2a_policies(session: Session) -> Sequence[Policy]:
    return session.exec(
        select(Policy).where(col(Policy.kind) == PolicyKind.A2A).order_by(col(Policy.created_at))
    ).all()


def policies_naming(session: Session, names: Sequence[str]) -> dict[str, list[str]]:
    """The a2a policies that name each sandbox profile, by the profile's name."""
    naming: dict[str, list[str]] = {name: [] for name in names}
    for policy in _a2a_policies(session):
        for name in sandbox_names(policy.document):
            if name in naming:
                naming[name].append(policy.id)
    return naming


def profiles_naming_policy(session: Session, policy_id: str) -> list[SandboxProfile]:
    """The sandbox profiles whose build or run network is this policy."""
    named = []
    for profile in session.exec(select(SandboxProfile).order_by(col(SandboxProfile.name))).all():
        network = SandboxSpec.model_validate(profile.spec).network
        if policy_id in (network.build.policy, network.run.policy):
            named.append(profile)
    return named


def create_profile(
    session: Session, name: str, spec_in: SandboxSpecIn
) -> tuple[SandboxProfile, bool]:
    spec = _spec(session, spec_in)
    document = spec.model_dump(mode="json")
    digest = digest_of(document)
    existing = profile_by_name(session, name)
    if existing is not None:
        if existing.digest != digest:
            raise ProfileConflictError(
                f"sandbox profile {name} already exists with another spec",
                code="sandbox_profile_conflict",
            )
        return existing, False

    _check(session, spec)
    profile = SandboxProfile(id=f"sbxprof_{uuid4().hex}", name=name, spec=document, digest=digest)
    session.add(profile)
    audit.record(
        session, "sandbox_profile_created", actor="operator", profile_id=profile.id, name=name
    )
    try:
        session.commit()
    except Exception:
        session.rollback()
        existing = profile_by_name(session, name)
        if existing is None or existing.digest != digest:
            raise
        return existing, False
    return profile, True


# A Run keeps the profile as it was when the Run was created, so a change never waits for one.
def update_profile(session: Session, profile_id: str, spec_in: SandboxSpecIn) -> SandboxProfile:
    profile = get_profile(session, profile_id)
    spec = _spec(session, spec_in)
    document = spec.model_dump(mode="json")
    digest = digest_of(document)
    if profile.digest == digest:
        session.commit()
        return profile

    _check(session, spec)
    session.exec(
        update(SandboxProfile)
        .where(col(SandboxProfile.id) == profile_id)
        .values(spec=document, digest=digest, updated_at=now_ts())
    )
    audit.record(
        session,
        "sandbox_profile_updated",
        actor="operator",
        profile_id=profile_id,
        name=profile.name,
    )
    session.commit()
    session.refresh(profile)
    return profile


def delete_profile(session: Session, profile_id: str) -> None:
    profile = get_profile(session, profile_id)
    # Held to the commit, so an a2a policy naming the profile meanwhile waits and then fails.
    session.exec(
        select(SandboxProfile).where(col(SandboxProfile.id) == profile_id).with_for_update()
    ).first()
    naming = policies_naming(session, [profile.name])[profile.name]
    if naming:
        session.rollback()
        raise ProfileBusyError(
            f"sandbox profile {profile.name} is named by a2a policy {', '.join(naming)}",
            code="sandbox_profile_named",
        )
    session.exec(delete(SandboxProfile).where(col(SandboxProfile.id) == profile_id))
    audit.record(
        session,
        "sandbox_profile_deleted",
        actor="operator",
        profile_id=profile_id,
        name=profile.name,
    )
    session.commit()


def branch_key(
    image_digest: str, recipe: str | None, build_network: dict[str, Any] | None, disk_gib: int
) -> str:
    """What makes two branches the same: the image, the recipe, what it could reach, the disk."""
    return digest_of(
        {"image": image_digest, "recipe": recipe, "network": build_network, "disk_gib": disk_gib}
    )


def _network(session: Session, ref: PolicyRef) -> dict[str, Any] | None:
    policy = session.get(Policy, ref.policy) if ref.policy else None
    return policy.document if policy else None


def snapshot(session: Session, profile: SandboxProfile) -> dict[str, Any]:
    """The profile as a Run takes it: the documents it names resolved, its branch key computed."""
    spec = SandboxSpec.model_validate(profile.spec)
    image = check_image(session, spec.image)
    check_tagged(session, image.id, SANDBOX, "sandbox_image_not_sandbox")
    recipe = get_recipe(session, spec.recipe) if spec.recipe else None
    build = _network(session, spec.network.build)
    return {
        "profile_id": profile.id,
        "name": profile.name,
        "digest": profile.digest,
        "image": {
            "id": image.id,
            "digest": image.digest,
            "url": image.url,
            "console": consoles_of(session, [image.id])[image.id],
        },
        "recipe": {"digest": recipe.digest, "script": recipe.script} if recipe else None,
        "runtime": spec.runtime.model_dump(mode="json"),
        "network": {"build": build, "run": _network(session, spec.network.run)},
        "limits": spec.limits.model_dump(mode="json"),
        "branch_key": branch_key(image.digest, spec.recipe, build, spec.runtime.disk_gib),
    }


def list_branches(
    session: Session,
    runner: str | None = None,
    profile: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> Sequence[SandboxBranch]:
    statement = select(SandboxBranch)
    if runner is not None:
        statement = statement.where(col(SandboxBranch.runner_id) == runner)
    if profile is not None:
        statement = statement.where(col(SandboxBranch.profile_id) == profile)
    ordered = statement.order_by(
        col(SandboxBranch.updated_at).desc(), col(SandboxBranch.runner_id), col(SandboxBranch.key)
    )
    return session.exec(ordered.offset(offset).limit(limit)).all()


def get_branch(session: Session, runner_id: str, key: str) -> SandboxBranch:
    branch = session.get(SandboxBranch, (runner_id, key))
    if branch is None:
        raise NotFoundError(
            f"runner {runner_id} keeps no branch {key}", code="sandbox_branch_not_found"
        )
    return branch


def report_branch(session: Session, runner_id: str, key: str, report: BranchReport) -> None:
    branch = session.get(SandboxBranch, (runner_id, key))
    was = branch.status if branch else None
    values: dict[str, Any] = {
        "profile_id": report.profile_id,
        "profile_name": report.profile_name,
        "image_id": report.image_id,
        "image_digest": report.image_digest,
        "recipe_digest": report.recipe_digest,
        "status": report.status,
        "size_bytes": report.size_bytes,
        "exit_code": report.exit_code,
        "log_tail": report.log_tail[-LOG_TAIL:] if report.log_tail else report.log_tail,
        "built_at": report.built_at,
        "used_at": report.used_at,
        "updated_at": now_ts(),
    }
    if branch is None:
        branch = SandboxBranch(
            runner_id=runner_id,
            key=key,
            profile_name=report.profile_name,
            image_id=report.image_id,
            image_digest=report.image_digest,
            status=report.status,
        )
    for name, value in values.items():
        setattr(branch, name, value)
    session.add(branch)
    if was != report.status:
        audit.record(
            session,
            "sandbox_branch_reported",
            actor="runner",
            runner_id=runner_id,
            key=key,
            status=report.status,
            profile=report.profile_name,
            exit_code=report.exit_code,
        )
    session.commit()


# The runner drops the cached file once no sandbox uses it; a Run that needs it again rebuilds it.
def delete_branch(session: Session, runner_id: str, key: str) -> None:
    branch = get_branch(session, runner_id, key)
    session.exec(
        delete(SandboxBranch).where(
            col(SandboxBranch.runner_id) == runner_id, col(SandboxBranch.key) == key
        )
    )
    audit.record(
        session,
        "sandbox_branch_deleted",
        actor="operator",
        runner_id=runner_id,
        key=key,
        profile=branch.profile_name,
    )
    session.commit()


def kept_branches(session: Session, runner_id: str) -> list[str]:
    statement = select(SandboxBranch.key).where(col(SandboxBranch.runner_id) == runner_id)
    return sorted(session.exec(statement).all())
