from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from naos_api import mcp_servers, mcp_tools
from naos_api.auth import Requires
from naos_api.clock import NowDep
from naos_api.features import Feature
from naos_api.mcp_servers import ServerCreate, ServerPatch, ServerView
from naos_api.models import MAX_INT, McpServer
from naos_api.routes.deps import SessionDep


def _view(session: SessionDep, server: McpServer) -> ServerView:
    return mcp_servers.view_servers(session, [server])[0]


router = APIRouter()


@router.post(
    "/mcp-servers", status_code=201, dependencies=[Depends(Requires(Feature.MCP_SERVERS_WRITE))]
)
def register_server(body: ServerCreate, session: SessionDep) -> ServerView:
    return _view(session, mcp_servers.register_server(session, body))


@router.get("/mcp-servers")
def list_servers(
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    offset: Annotated[int, Query(ge=0, le=MAX_INT)] = 0,
) -> list[ServerView]:
    return mcp_servers.list_servers(session)[offset : offset + limit]


@router.get("/mcp-servers/{name}")
def get_server(name: str, session: SessionDep, now: NowDep) -> ServerView:
    return mcp_servers.get_server(session, name, now)


@router.patch("/mcp-servers/{name}", dependencies=[Depends(Requires(Feature.MCP_SERVERS_WRITE))])
def patch_server(name: str, body: ServerPatch, session: SessionDep, now: NowDep) -> ServerView:
    return _view(session, mcp_servers.patch_server(session, name, body, now))


@router.post(
    "/mcp-servers/{name}/disable", dependencies=[Depends(Requires(Feature.MCP_SERVERS_WRITE))]
)
def disable_server(name: str, session: SessionDep, now: NowDep) -> ServerView:
    return _view(session, mcp_servers.disable_server(session, name, now))


@router.post(
    "/mcp-servers/{name}/enable", dependencies=[Depends(Requires(Feature.MCP_SERVERS_WRITE))]
)
def enable_server(name: str, session: SessionDep, now: NowDep) -> ServerView:
    return _view(session, mcp_servers.enable_server(session, name, now))


class ToolRead(BaseModel):
    name: str
    description: str


class ToolsRead(BaseModel):
    server: str
    tools: list[ToolRead]
    runner_id: str | None
    listed_at: int | None
    # False when no runner answered and the list is the one kept from the last answer.
    live: bool
    failure: str | None


@router.get("/mcp-servers/{name}/tools")
async def server_tools(name: str, request: Request, now: NowDep) -> ToolsRead:
    listed = await mcp_tools.list_tools(
        request.app.state.db, request.app.state.content_hub, name, now
    )
    return ToolsRead(
        server=listed.server,
        tools=[ToolRead(**tool) for tool in listed.tools],
        runner_id=listed.runner_id,
        listed_at=listed.listed_at,
        live=listed.live,
        failure=listed.failure,
    )
