from collections.abc import Sequence
from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Query
from pydantic import BaseModel

from naos_api import audit, runs
from naos_api.clock import NowDep
from naos_api.models import MAX_INT, AuditEvent
from naos_api.routes.deps import SessionDep


class AuditEventRead(BaseModel):
    seq: int
    id: str
    at: int
    received_at: int
    source: str
    event: str
    actor: str
    run_id: str | None
    vm_id: str | None
    runner_id: str | None
    data: dict[str, Any]
    user_id: str | None = None
    user: str | None = None

    @classmethod
    def of(cls, event: AuditEvent, who: audit.Who | None = None) -> Self:
        read = cls.model_validate(event, from_attributes=True)
        if who is not None:
            read.user_id, read.user = who.user_id, who.name
        return read


# The user is the name an event was made under, kept even after a rename or a delete.
def _read(session: SessionDep, events: Sequence[AuditEvent]) -> list[AuditEventRead]:
    people = audit.users_of(session, [event.id for event in events])
    return [AuditEventRead.of(event, people.get(event.id)) for event in events]


router = APIRouter()


@router.get("/runs/{run_id}/events")
def run_events(
    run_id: str,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=10_000)] = 1000,
) -> list[AuditEventRead]:
    runs.get_run(session, run_id)
    return _read(session, audit.timeline(session, run_id, limit))


@router.get("/audit")
def search_events(
    session: SessionDep,
    runner_id: str | None = None,
    image_id: str | None = None,
    profile_id: str | None = None,
    run_id: str | None = None,
    secret: str | None = None,
    decision: Literal["allow", "deny"] | None = None,
    server: Annotated[str | None, Query(max_length=256)] = None,
    event: Annotated[list[str] | None, Query(max_length=100)] = None,
    since: Annotated[int | None, Query(ge=0, le=MAX_INT)] = None,
    after: Annotated[int | None, Query(ge=0, le=MAX_INT)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    order: Literal["asc", "desc"] = "asc",
) -> list[AuditEventRead]:
    found = audit.search(
        session,
        runner_id=runner_id,
        events=event or [],
        since=since,
        after=after,
        limit=limit,
        newest_first=order == "desc",
        image_id=image_id,
        profile_id=profile_id,
        run_id=run_id,
        secret=secret,
        decision=decision,
        server=server,
    )
    return _read(session, found)


@router.get("/audit/summary")
def summarize_events(session: SessionDep, now: NowDep) -> audit.Summary:
    return audit.summary(session, now)


@router.get("/audit/{event_id}")
def read_event(event_id: str, session: SessionDep) -> AuditEventRead:
    return _read(session, [audit.find(session, event_id)])[0]
