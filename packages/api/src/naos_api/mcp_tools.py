import asyncio
import json
import re
from dataclasses import dataclass, replace
from typing import Any

from sqlmodel import Session, col, select

from naos_api import audit
from naos_api.content_hub import ContentHub, Piece
from naos_api.db import Database
from naos_api.errors import ContentUnavailableError, NotFoundError
from naos_api.mcp import TOOLS
from naos_api.models import McpServer, McpServerTools
from naos_api.secrets import issue_credentials

MAX_TOOLS = 500
MAX_DESCRIPTION = 200
# The answer travels as one range of the content socket, so it fits one.
ANSWER_BYTES = 256 * 1024
# The web waits 10 seconds for the api, so a runner that does not answer by then is passed over.
MAX_SECONDS = 8
CREDENTIAL_SECONDS = 60
TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")


@dataclass(frozen=True)
class ToolList:
    server: str
    tools: list[dict[str, str]]
    runner_id: str | None
    listed_at: int | None
    live: bool
    # What the last runner asked said instead of a list, with the error id of its log.
    failure: str | None = None


def _asked(session: Session, name: str, now: int) -> tuple[dict[str, Any], str | None, int]:
    server = session.exec(select(McpServer).where(col(McpServer.name) == name)).first()
    if server is None:
        raise NotFoundError(f"mcp server {name} is not registered", code="mcp_server_not_found")
    value = None
    if server.credential:
        issued = issue_credentials(session, [server.credential], now, CREDENTIAL_SECONDS)
        if server.credential not in issued:
            raise ContentUnavailableError(
                f"the credential {server.credential} of {name} is missing or expired",
                code="mcp_credential_missing",
            )
        value = issued[server.credential].value
    doc = {
        "name": server.name,
        "url": server.url,
        "credential": server.credential,
        "timeout_seconds": server.timeout_seconds,
        "max_calls_per_minute": server.max_calls_per_minute,
    }
    return {"server": doc, "credential": value}, server.credential, server.timeout_seconds


def _tools(data: bytes) -> list[dict[str, str]]:
    listed = json.loads(data)
    if not isinstance(listed, list):
        raise ValueError("not a list")
    tools = []
    for item in listed[:MAX_TOOLS]:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not TOOL_NAME.fullmatch(name):
            continue
        description = item.get("description")
        text = description if isinstance(description, str) else ""
        tools.append({"name": name, "description": " ".join(text.split())[:MAX_DESCRIPTION]})
    return sorted(tools, key=lambda tool: tool["name"])


def _kept(session: Session, name: str) -> ToolList:
    row = session.get(McpServerTools, name)
    if row is None:
        return ToolList(name, [], None, None, live=False)
    return ToolList(name, row.tools, row.runner_id, row.listed_at, live=False)


def _keep(
    session: Session, name: str, tools: list[dict[str, str]], runner_id: str, now: int
) -> None:
    row = session.get(McpServerTools, name) or McpServerTools(
        server=name, tools=[], runner_id=runner_id, listed_at=now
    )
    row.tools, row.runner_id, row.listed_at = tools, runner_id, now
    session.add(row)
    audit.record(
        session,
        "mcp_tools_listed",
        actor="operator",
        runner_id=runner_id,
        name=name,
        tools=len(tools),
    )
    session.commit()


async def list_tools(db: Database, hub: ContentHub, name: str, now: int) -> ToolList:
    """Asks a connected runner for the tools the server lists, else answers the last list kept."""

    if name in TOOLS:
        built_in = [{"name": tool, "description": ""} for tool in sorted(TOOLS[name])]
        return ToolList(name, built_in, None, now, live=True)

    def asked() -> tuple[dict[str, Any], str | None, int]:
        with Session(db.engine) as session:
            return _asked(session, name, now)

    tools_ask, _, timeout = await asyncio.to_thread(asked)
    frame = {"tools": tools_ask, "length": ANSWER_BYTES}
    failure = None
    for runner_id in hub.runners():
        try:
            answer = await hub.ask(runner_id, frame, min(timeout, MAX_SECONDS))
        except ContentUnavailableError as err:
            failure = f"runner {runner_id}: {err}"
            continue
        if not isinstance(answer, Piece):
            continue
        try:
            tools = _tools(answer.data)
        except (ValueError, TypeError):
            continue

        def keep(tools: list[dict[str, str]] = tools, runner_id: str = runner_id) -> None:
            with Session(db.engine) as session:
                _keep(session, name, tools, runner_id, now)

        await asyncio.to_thread(keep)
        return ToolList(name, tools, runner_id, now, live=True)

    def kept() -> ToolList:
        with Session(db.engine) as session:
            return replace(_kept(session, name), failure=failure)

    return await asyncio.to_thread(kept)
