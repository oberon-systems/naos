from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import Field

from naos_api import a2a_agents
from naos_api.a2a_agents import AgentCreate, AgentPatch, AgentView, CardView
from naos_api.auth import Requires
from naos_api.clock import NowDep
from naos_api.features import Feature
from naos_api.models import MAX_INT, A2aAgent
from naos_api.routes.deps import SessionDep
from naos_api.spec import StrictModel

WRITE = [Depends(Requires(Feature.A2A_AGENTS_WRITE))]


class PinIn(StrictModel):
    digest: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


def _view(session: SessionDep, agent: A2aAgent) -> AgentView:
    return a2a_agents.view_agents(session, [agent])[0]


router = APIRouter()


@router.post("/a2a-agents", status_code=201, dependencies=WRITE)
def register_agent(body: AgentCreate, session: SessionDep) -> AgentView:
    return _view(session, a2a_agents.register_agent(session, body))


@router.get("/a2a-agents")
def list_agents(
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    offset: Annotated[int, Query(ge=0, le=MAX_INT)] = 0,
) -> list[AgentView]:
    return a2a_agents.list_agents(session)[offset : offset + limit]


@router.get("/a2a-agents/{name}")
def get_agent(name: str, session: SessionDep) -> AgentView:
    return _view(session, a2a_agents.get_agent_row(session, name))


@router.patch("/a2a-agents/{name}", dependencies=WRITE)
def patch_agent(name: str, body: AgentPatch, session: SessionDep, now: NowDep) -> AgentView:
    return _view(session, a2a_agents.patch_agent(session, name, body, now))


@router.post("/a2a-agents/{name}/disable", dependencies=WRITE)
def disable_agent(name: str, session: SessionDep, now: NowDep) -> AgentView:
    return _view(session, a2a_agents.disable_agent(session, name, now))


@router.post("/a2a-agents/{name}/enable", dependencies=WRITE)
def enable_agent(name: str, session: SessionDep, now: NowDep) -> AgentView:
    return _view(session, a2a_agents.enable_agent(session, name, now))


@router.get("/a2a-agents/{name}/card")
def kept_card(name: str, session: SessionDep) -> CardView:
    return a2a_agents.kept_card(session, name)


@router.post("/a2a-agents/{name}/card", dependencies=WRITE)
async def fetch_card(name: str, request: Request, now: NowDep) -> CardView:
    return await a2a_agents.fetch_card(
        request.app.state.db, request.app.state.content_hub, name, now
    )


@router.post("/a2a-agents/{name}/pin", dependencies=WRITE)
def pin_card(name: str, body: PinIn, session: SessionDep, now: NowDep) -> AgentView:
    return _view(session, a2a_agents.pin_card(session, name, body.digest, now))
