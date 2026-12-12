from typing import Annotated, Self

from fastapi import APIRouter, Depends, Response
from pydantic import AnyUrl, BaseModel, Field, UrlConstraints, field_validator
from sqlmodel import Session

from naos_api.audit import Actor
from naos_api.auth import Requires
from naos_api.errors import PolicyError
from naos_api.features import Feature
from naos_api.images import service as images
from naos_api.images.agents import Agent, Console, Manifest, Tag
from naos_api.models import MAX_INT, Image
from naos_api.network import resolve_host
from naos_api.routes.deps import SessionDep
from naos_api.spec import Digest, ImageId, StrictModel

Version = Annotated[str, Field(pattern=r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$")]
Name = Annotated[str, Field(pattern=r"^[0-9A-Za-z][0-9A-Za-z ._+-]{0,63}$")]
SourceUrl = Annotated[AnyUrl, UrlConstraints(max_length=2048, allowed_schemes=["https"])]


class ImageCreate(StrictModel):
    id: ImageId
    version: Version
    digest: Digest
    url: SourceUrl
    name: Name | None = None
    size_bytes: Annotated[int, Field(ge=1, le=2**63 - 1)] | None = None
    built_at: Annotated[int, Field(ge=0, le=MAX_INT)] | None = None
    # Without one the agents of the image are not stated, and Runs on it are not checked.
    manifest: Manifest | None = None

    @field_validator("url")
    @classmethod
    def _no_credentials(cls, url: AnyUrl) -> AnyUrl:
        if url.username or url.password:
            raise ValueError("image url must not carry credentials")
        try:
            resolve_host(url.host or "")
        except PolicyError as err:
            raise ValueError(str(err)) from None
        return url


class ImageRead(BaseModel):
    id: str
    version: str
    digest: str
    url: str
    name: str | None
    size_bytes: int | None
    built_at: int | None
    created_at: int
    runs_open: int
    runs_total: int
    agents: list[Agent] | None
    console: Console
    checkpoint: bool
    tags: list[str]

    @classmethod
    def of(
        cls,
        image: Image,
        usage: images.Usage,
        agents: list[Agent] | None,
        console: Console,
        checkpoint: bool,
        tags: list[str],
    ) -> Self:
        return cls(
            id=image.id,
            version=image.version,
            digest=image.digest,
            url=image.url,
            name=image.name,
            size_bytes=image.size_bytes,
            built_at=image.built_at,
            created_at=image.created_at,
            runs_open=usage.open,
            runs_total=usage.total,
            agents=agents,
            console=console,
            checkpoint=checkpoint,
            tags=tags,
        )


router = APIRouter()


def register(session: Session, body: ImageCreate, actor: Actor = "operator") -> tuple[Image, bool]:
    if body.manifest is not None and f"sha256:{body.manifest.sha256}" != body.digest:
        raise PolicyError(
            "the manifest was written for another image: its sha256 is not the digest",
            code="manifest_digest_mismatch",
        )
    entry = Image(**body.model_dump(exclude={"url", "manifest"}), url=str(body.url))
    agents = (body.manifest.sorted_agents() or None) if body.manifest else None
    console = body.manifest.console if body.manifest else None
    checkpoint = body.manifest.checkpoint if body.manifest else False
    tags = body.manifest.sorted_tags() if body.manifest else None
    return images.register_image(session, entry, agents, console, actor, checkpoint, tags)


@router.post("/images", status_code=201, dependencies=[Depends(Requires(Feature.IMAGES_WRITE))])
def create_image(body: ImageCreate, session: SessionDep, response: Response) -> ImageRead:
    image, created = register(session, body)
    if not created:
        response.status_code = 200
    return _read(session, image)


def _read(session: Session, image: Image) -> ImageRead:
    usage = images.usage(session).get(image.id, images.Usage())
    return ImageRead.of(
        image,
        usage,
        images.agents_of(session, [image.id]).get(image.id),
        images.consoles_of(session, [image.id])[image.id],
        image.id in images.checkpoints_of(session, [image.id]),
        images.tags_of(session, [image.id])[image.id],
    )


@router.get("/images")
def list_images(session: SessionDep, tag: Tag | None = None) -> list[ImageRead]:
    usage = images.usage(session)
    catalog = images.list_images(session)
    ids = [image.id for image in catalog]
    agents = images.agents_of(session, ids)
    consoles = images.consoles_of(session, ids)
    checkpoints = images.checkpoints_of(session, ids)
    tags = images.tags_of(session, ids)
    return [
        ImageRead.of(
            image,
            usage.get(image.id, images.Usage()),
            agents.get(image.id),
            consoles[image.id],
            image.id in checkpoints,
            tags[image.id],
        )
        for image in catalog
        if tag is None or tag in tags[image.id]
    ]


@router.get("/images/{image_id}")
def get_image(image_id: str, session: SessionDep) -> ImageRead:
    return _read(session, images.get_image(session, image_id))


@router.delete(
    "/images/{image_id}", status_code=204, dependencies=[Depends(Requires(Feature.IMAGES_WRITE))]
)
def delete_image(image_id: str, session: SessionDep) -> None:
    images.delete_image(session, image_id)
