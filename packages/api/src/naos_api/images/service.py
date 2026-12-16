from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, cast

from sqlmodel import Session, case, col, delete, func, or_, select

from naos_api import audit
from naos_api.errors import ImageBusyError, ImageConflictError, NotFoundError, PolicyError
from naos_api.images.agents import DEFAULT_CONSOLE, DEFAULT_TAGS, Agent, Console
from naos_api.lifecycle import TERMINAL, RunStatus
from naos_api.model import start_provider
from naos_api.models import (
    Image,
    ImageCheckpoint,
    ImageConsole,
    ImageHarness,
    ImageTag,
    Run,
    RunBrowser,
    RunSandbox,
    SandboxBranch,
)
from naos_api.spec import ImageRef

FIELDS = ("id", "version", "digest", "url", "name", "size_bytes", "built_at")
# Every table that names an image by a plain column; a delete of the image walks them.
DEPENDENTS: tuple[tuple[type[Any], str], ...] = (
    (ImageHarness, "image_id"),
    (ImageConsole, "image_id"),
    (ImageCheckpoint, "image_id"),
    (ImageTag, "image_id"),
    # A branch of a deleted image is never used again, and its runner drops the file.
    (SandboxBranch, "image_id"),
)
# A Run's sandbox and browser are its history and keep the image they named, as its spec does.
KEEPS_IMAGE = (RunSandbox, RunBrowser)


@dataclass(frozen=True)
class Usage:
    open: int = 0
    total: int = 0


def _find(session: Session, image_id: str, digest: str) -> Image | None:
    by_digest = session.exec(select(Image).where(col(Image.digest) == digest)).first()
    return by_digest or session.get(Image, image_id)


def _replay(
    session: Session,
    image: Image,
    entry: Image,
    agents: list[Agent] | None,
    console: Console | None,
    checkpoint: bool,
    tags: list[str] | None,
) -> Image:
    if (
        any(getattr(image, name) != getattr(entry, name) for name in FIELDS)
        or agents_of(session, [image.id]).get(image.id) != agents
        or consoles_of(session, [image.id])[image.id] != (console or DEFAULT_CONSOLE)
        or (image.id in checkpoints_of(session, [image.id])) != checkpoint
        or tags_of(session, [image.id])[image.id] != (tags or list(DEFAULT_TAGS))
    ):
        raise ImageConflictError(
            f"image {image.id} is already registered with another version, digest, url or facts"
        )
    return image


def register_image(
    session: Session,
    entry: Image,
    agents: list[Agent] | None = None,
    console: Console | None = None,
    actor: audit.Actor = "operator",
    checkpoint: bool = False,
    tags: list[str] | None = None,
) -> tuple[Image, bool]:
    existing = _find(session, entry.id, entry.digest)
    if existing is not None:
        return _replay(session, existing, entry, agents, console, checkpoint, tags), False

    session.add(entry)
    for agent in agents or []:
        spec = agent.model_dump(mode="json", exclude={"name"})
        session.add(ImageHarness(image_id=entry.id, name=agent.name, spec=spec))
    if console is not None:
        session.add(ImageConsole(image_id=entry.id, console=console))
    if checkpoint:
        session.add(ImageCheckpoint(image_id=entry.id))
    for tag in tags or []:
        session.add(ImageTag(image_id=entry.id, tag=tag))
    data: dict[str, Any] = {"image_id": entry.id, "version": entry.version, "digest": entry.digest}
    if agents:
        data["agents"] = [agent.name for agent in agents]
    if tags:
        data["tags"] = tags
    audit.record(session, "image_registered", actor=actor, **data)
    try:
        session.commit()
    except Exception:
        session.rollback()
        existing = _find(session, entry.id, entry.digest)
        if existing is None:
            raise
        return _replay(session, existing, entry, agents, console, checkpoint, tags), False
    return entry, True


def agents_of(session: Session, image_ids: Sequence[str]) -> dict[str, list[Agent]]:
    """The stated agents of each image, by name; an image without a manifest is left out."""
    statement = select(ImageHarness).where(col(ImageHarness.image_id).in_(image_ids))
    found: dict[str, list[Agent]] = {}
    for row in session.exec(statement.order_by(col(ImageHarness.name))).all():
        found.setdefault(row.image_id, []).append(Agent(name=row.name, **row.spec))
    return found


def consoles_of(session: Session, image_ids: Sequence[str]) -> dict[str, Console]:
    """The console tty of each image; one registered without a manifest boots on ttyS0."""
    statement = select(ImageConsole).where(col(ImageConsole.image_id).in_(image_ids))
    stated = {row.image_id: cast(Console, row.console) for row in session.exec(statement).all()}
    return {image_id: stated.get(image_id, DEFAULT_CONSOLE) for image_id in image_ids}


def checkpoints_of(session: Session, image_ids: Sequence[str]) -> set[str]:
    """The images whose guest can freeze its workspace for a checkpoint."""
    statement = select(ImageCheckpoint.image_id).where(col(ImageCheckpoint.image_id).in_(image_ids))
    return set(session.exec(statement).all())


def tags_of(session: Session, image_ids: Sequence[str]) -> dict[str, list[str]]:
    """What each image is for, sorted; one registered without tags is an agent image."""
    statement = select(ImageTag).where(col(ImageTag.image_id).in_(image_ids))
    stated: dict[str, list[str]] = {}
    for row in session.exec(statement.order_by(col(ImageTag.tag))).all():
        stated.setdefault(row.image_id, []).append(row.tag)
    return {image_id: stated.get(image_id, list(DEFAULT_TAGS)) for image_id in image_ids}


def check_tagged(session: Session, image_id: str, tag: str, code: str) -> None:
    if tag not in tags_of(session, [image_id])[image_id]:
        raise PolicyError(f"image {image_id} is not tagged {tag}", code=code)


def list_images(session: Session) -> Sequence[Image]:
    statement = select(Image).order_by(col(Image.created_at).desc(), col(Image.id))
    return session.exec(statement).all()


def get_image(session: Session, image_id: str) -> Image:
    image = session.get(Image, image_id)
    if image is None:
        raise NotFoundError(f"image {image_id} does not exist", code="image_not_found")
    return image


# The image a Run boots lives in its spec, so SQLite and PostgreSQL read it by JSON path.
def booted_image() -> Any:
    return col(Run.spec)[("image", "id")].as_string()


# One grouped read for the whole catalog, whatever its length.
def usage(session: Session) -> dict[str, Usage]:
    image_id = booted_image()
    is_open = case((col(Run.status).not_in(TERMINAL), 1), else_=0)
    statement = select(image_id, func.count(), func.sum(is_open)).group_by(image_id)
    return {
        str(found): Usage(open=int(opened or 0), total=int(total))
        for found, total, opened in session.exec(statement).all()
    }


def _using(image_id: str) -> Any:
    sandboxed = select(RunSandbox.run_id).where(col(RunSandbox.image_id) == image_id)
    browsing = select(RunBrowser.run_id).where(col(RunBrowser.image_id) == image_id)
    return or_(booted_image() == image_id, col(Run.id).in_(sandboxed), col(Run.id).in_(browsing))


def _busy_detail(session: Session, image: Image) -> str:
    active = session.exec(
        select(Run.seq, Run.status)
        .where(_using(image.id), col(Run.status).not_in(TERMINAL))
        .order_by(col(Run.seq).desc())
    ).all()
    named = " and ".join(f"#{seq} {RunStatus(status)}" for seq, status in active)
    return f"image {image.id} is used by {named or 'an active run'}. Delete it once they end."


def delete_image(session: Session, image_id: str) -> None:
    image = get_image(session, image_id)
    busy = select(Run.id).where(_using(image_id), col(Run.status).not_in(TERMINAL))
    result = session.exec(delete(Image).where(col(Image.id) == image_id, ~busy.exists()))
    if result.rowcount == 1:
        for model, column in DEPENDENTS:
            session.exec(delete(model).where(col(getattr(model, column)) == image_id))
        audit.record(
            session,
            "image_deleted",
            actor="operator",
            image_id=image.id,
            version=image.version,
            digest=image.digest,
        )
    session.commit()
    if result.rowcount != 1:
        raise ImageBusyError(_busy_detail(session, image))


def check_image(session: Session, ref: ImageRef) -> Image:
    image = session.get(Image, ref.id)
    if image is None or image.digest != ref.digest:
        raise PolicyError(
            f"image {ref.id} with digest {ref.digest} is not a registered image",
            code="image_not_registered",
        )
    return image


def check_agent(
    session: Session, image_id: str, harness: str, model: dict[str, Any] | None
) -> None:
    """An image that states its agents boots only those, on a start model they can speak to."""
    stated = agents_of(session, [image_id]).get(image_id)
    if stated is None:
        return
    agent = next((agent for agent in stated if agent.name == harness), None)
    if agent is None:
        raise PolicyError(f"image {image_id} has no agent {harness}", code="image_agent_missing")
    provider = start_provider(model, harness) if model else None
    if provider is not None and provider["api"] not in agent.apis:
        raise PolicyError(
            f"agent {harness} of image {image_id} speaks no api of provider {provider['name']}",
            code="image_agent_api_mismatch",
        )
