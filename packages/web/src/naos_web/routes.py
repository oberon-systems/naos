import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from http import HTTPStatus
from typing import Annotated, Literal
from urllib.parse import parse_qsl
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Path, Query, Request, WebSocket, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from naos_web import (
    agents,
    browser,
    changes,
    checkpoints,
    confirm,
    events,
    gates,
    new_run,
    profiles,
    register,
    run_a2a,
    run_mcp,
    sandboxes,
    terminal,
)
from naos_web import audit as trail
from naos_web import grants as grant_views
from naos_web import policies as documents
from naos_web import secrets as vault
from naos_web import servers as mcp_servers
from naos_web.client import ApiClient, ApiError, Choices, Dashboard, ImageDetail, Row, RunDetail
from naos_web.clock import NowDep
from naos_web.format import ago
from naos_web.harness import harness_name
from naos_web.pages import (
    ACCESS_HINT,
    AGENT_COLUMNS,
    AGENT_CREDENTIAL_NOTE,
    AGENT_DISABLE_NOTE,
    AGENT_EDIT_NOTE,
    AGENT_ENTRY_NOTE,
    AGENT_FILTERS,
    AGENT_HOLDING_NOTE,
    AGENT_NAMING_NOTE,
    AGENT_REGISTER_NOTE,
    AGENTS_NOTE,
    BRANCH_COLUMNS,
    BRANCH_FILTERS,
    BRANCH_NOTE,
    BRANCHES_NOTE,
    BUDGET_NOTE,
    CALLS_NOTE,
    CARD_NOTE,
    COPY_NOTE,
    CREDENTIAL_NOTE,
    DISABLE_NOTE,
    EDIT_NOTE,
    ENTRY_NOTE,
    ERASED_NOTE,
    EXISTS_NOTE,
    EXITS,
    EXPIRY_NOTE,
    FENCING,
    FORM_NOTE,
    GATES_NOTE,
    HELD_NOTE,
    HOLDING_NOTE,
    IDENTITY_NOTE,
    IMAGE_COLUMNS,
    IMAGE_FILTERS,
    IMAGE_NOTE,
    ISSUED_NOTE,
    LEASE_NOTE,
    LIFECYCLE,
    MOUNT_NOTE,
    NAMED_BY_NOTE,
    NAMED_NOTE,
    NAMING_NOTE,
    NAV,
    NEVER_NOTE,
    OPEN_NOTE,
    PAGES,
    POLICIES_NOTE,
    POLICY_COLUMNS,
    POLICY_FILTERS,
    POLICY_FORM_HINTS,
    POLICY_FORM_NOTE,
    POLICY_NOTE,
    PROFILE_COLUMNS,
    PROFILE_FILTERS,
    PROFILE_NOTE,
    RECIPE_NOTE,
    REGISTER_NOTE,
    ROTATE_NOTE,
    RUN_COLUMNS,
    RUN_FILTERS,
    RUNNER_COLUMNS,
    RUNNER_FILTERS,
    RUNNER_NOTE,
    SANDBOX_COLUMNS,
    SANDBOX_COPY_NOTE,
    SANDBOX_FILTERS,
    SANDBOX_FORM_NOTE,
    SANDBOX_NETWORK_NOTE,
    SANDBOX_NOTE,
    SECRET_COLUMNS,
    SECRET_FILTERS,
    SECRETS_NOTE,
    SENT_ONCE_NOTE,
    SERVER_COLUMNS,
    SERVER_FILTERS,
    SERVERS_NOTE,
    SOURCE_NOTE,
    START_HINT,
    START_NOTE,
    STATUS_TONE,
    SUBSCRIPTION_HINT,
    TYPED_ONCE_NOTE,
    USED_NOTE,
    WORKSPACE_HINT,
    WRITE_ONLY_NOTE,
    ListPage,
    Summary,
    TileValue,
    shown_status,
)
from naos_web.refusals import REFUSALS
from naos_web.rows import (
    RunDetailRow,
    catalog,
    direct_console,
    fleet,
    image_busy_note,
    image_detail,
    image_rows,
    pick,
    pick_images,
    run_detail,
    run_rows,
    runner_detail,
    runner_rows,
)

log = logging.getLogger(__name__)
MAX_FORM_BYTES = 1024 * 1024
MAX_DECISION_BYTES = 32 * 1024 * 1024
MAX_FIELDS = 200_000
OUTBOX_FRAMES = 256


# The id comes from the page's own path, so the download name keeps only characters a header can.
def attachment(name: str) -> dict[str, str]:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return {"Content-Disposition": f'attachment; filename="{safe}"'}


State = Literal["all", "active", "queued", "waiting_merge", "failed"]
Tab = Literal["overview", "terminal", "logs", "changes", "gates", "grants", "browser"]
Network = tuple[gates.Decision, int, str | None]
ShellView = tuple[gates.Decision, int]
ModelView = tuple[gates.Decision, int]
McpView = tuple[gates.McpDecision, int]
StateQuery = Annotated[State, Query()]
Fleet = Literal["all", "live", "stale", "revoked"]
FleetQuery = Annotated[Fleet, Query()]
Usage = Literal["all", "in_use", "unused"]
UsageQuery = Annotated[Usage, Query()]
Used = Literal["all", "used", "unused"]
UsedQuery = Annotated[Used, Query()]
SearchQuery = Annotated[str, Query(max_length=128)]

LOG_KINDS: tuple[tuple[events.Kind, str], ...] = (
    ("all", "All"),
    ("api", "API"),
    ("runner", "Runner"),
    ("errors", "Errors"),
)

router = APIRouter()


def render(
    request: Request, page: ListPage, summary: Summary | None = None, **context: object
) -> HTMLResponse:
    templates: Jinja2Templates = request.app.state.templates
    template = str(context.pop("template", "list_page.html"))
    return templates.TemplateResponse(
        request,
        template,
        {
            "nav": NAV,
            "page": page,
            "summary": summary or Summary(),
            "api_endpoint": request.app.state.api_endpoint,
            "standalone": not wants_fragment(request),
            **context,
        },
    )


# Active runs are the ones on a slot right now, which is not every open run.
def tiles(summary: Row, runners: list[Row], now: int) -> Summary:
    counts: dict[str, int] = summary["counts"]
    active = sum(counts[status] for status in ("STARTING", "STARTED", "STOPPING", "COLLECTING"))
    slots = sum(runner["capacity"] or 0 for runner in runners if runner["status"] == "live")
    oldest: int | None = summary["oldest_pending_at"]
    waiting = counts["WAITING_MERGE"]
    return Summary(
        values={
            "active": TileValue(str(active), f"of {slots} runner slots"),
            "queued": TileValue(
                str(counts["PENDING"]),
                "" if oldest is None else f"oldest waiting {ago(oldest, now).removesuffix(' ago')}",
            ),
            "waiting_merge": TileValue(str(waiting), "needs approval" if waiting else ""),
            "failed": TileValue(
                str(summary["failed_24h"]), str(summary["last_failure_reason"] or "")
            ),
        }
    )


def runs_page(
    request: Request, board: Dashboard, state: State, now: int, fragment: bool
) -> HTMLResponse:
    return render(
        request,
        PAGES["runs"],
        tiles(board.summary, board.runners, now),
        template="runs_fragment.html" if fragment else "runs.html",
        runs=run_rows(board.runs, board.runners, now),
        runners=runner_rows(board.runners, now),
        live_runners=sum(1 for runner in board.runners if runner["status"] == "live"),
        open_runs=board.summary["open"],
        run_filters=RUN_FILTERS,
        run_columns=RUN_COLUMNS,
        status_tone=STATUS_TONE,
        lifecycle=LIFECYCLE,
        exits=EXITS,
        fencing=FENCING,
        state=state,
    )


def terminal_view(request: Request, run_id: str, status: str) -> terminal.TerminalView:
    return terminal.view(run_id, status, request.app.state.api_attach_url)


# hx-boost on the nav sends HX-Request too, but that swap replaces the whole body,
# so only a request aimed inside the page may answer without the shell.
def wants_fragment(request: Request) -> bool:
    return (
        request.headers.get("HX-Request") == "true" and request.headers.get("HX-Boosted") != "true"
    )


def _logged(request: Request, err: ApiError) -> None:
    log.warning("%s %s: %s", request.method, request.url.path, err, exc_info=err.__cause__)


# A failure is rendered into whatever asked for it: the page, the swapped body, or
# the overlay. Answering with the wrong one nests a whole document inside an element.
def failed(request: Request, page: ListPage, err: ApiError) -> HTMLResponse:
    _logged(request, err)
    template = "page_error.html" if wants_fragment(request) else "unreachable.html"
    return render(request, page, template=template, reason=str(err))


def failed_overlay(request: Request, page: ListPage, err: ApiError) -> HTMLResponse:
    _logged(request, err)
    template = "overlay_error.html" if wants_fragment(request) else "unreachable.html"
    return render(request, page, template=template, reason=str(err))


@router.get("/", include_in_schema=False)
def index() -> RedirectResponse:
    return RedirectResponse("/runs", status_code=307)


@router.get("/runs", response_class=HTMLResponse)
async def runs(request: Request, now: NowDep, state: StateQuery = "all") -> HTMLResponse:
    api: ApiClient = request.app.state.api
    fragment = wants_fragment(request)
    try:
        board = await api.dashboard(None if state == "all" else state)
    except ApiError as err:
        return failed(request, PAGES["runs"], err)
    return runs_page(request, board, state, now, fragment)


@router.post("/runs/{run_id}/cancel", response_class=HTMLResponse)
async def cancel_run(
    request: Request, run_id: str, now: NowDep, state: StateQuery = "all"
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        await api.stop_run(run_id)
        board = await api.dashboard(None if state == "all" else state)
    except ApiError as err:
        return failed(request, PAGES["runs"], err)
    return runs_page(request, board, state, now, fragment=True)


NEW_RUN_STEPS = ("Profile", "Configure", "Save & run")
PROFILE_LIST = "new-run-profiles"


def _dialog(
    request: Request, step: int, draft: new_run.Draft, template: str = "", **context: object
) -> HTMLResponse:
    fragment = wants_fragment(request)
    return render(
        request,
        PAGES["runs"],
        None,
        template=template or ("new_run_overlay.html" if fragment else "new_run_page.html"),
        step=step,
        steps=NEW_RUN_STEPS,
        draft=draft,
        **context,
    )


# The dialog posts urlencoded forms only, so the stdlib parser spares a multipart dependency.
async def _body(request: Request, limit: int) -> list[tuple[str, str]]:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "the form is too large")
    try:
        return parse_qsl(body.decode(), keep_blank_values=True, max_num_fields=MAX_FIELDS)
    except (UnicodeDecodeError, ValueError) as err:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "the form is malformed") from err


async def _form(request: Request) -> dict[str, str]:
    return dict(await _body(request, MAX_FORM_BYTES))


async def _profile(api: ApiClient, draft: new_run.Draft) -> Row | None:
    return await api.profile(draft.profile) if draft.profile else None


def _profile_step(
    request: Request,
    draft: new_run.Draft,
    profiles: list[Row],
    query: str = "",
    template: str = "",
    back: bool = False,
) -> HTMLResponse:
    return _dialog(
        request,
        1,
        draft,
        template,
        back=back,
        profiles=[
            {**row, "usage": new_run.usage(row), "line": new_run.runtime_line(row["spec"])}
            for row in profiles
        ],
        query=query,
    )


def _configure_step(
    request: Request,
    draft: new_run.Draft,
    profile: Row | None,
    choices: Choices,
    notice: str = "",
) -> HTMLResponse:
    return _dialog(
        request,
        2,
        draft,
        profile=profile,
        fields=new_run.configure_fields(draft, profile, choices),
        image=new_run.image_field(draft, choices.images),
        runner=new_run.runner_field(draft, choices.runners),
        edited=len(draft.edited(profile)),
        notice=notice,
    )


def _profile_label(draft: new_run.Draft, profile: Row | None) -> str:
    if draft.mode == "new" and draft.name:
        return draft.name
    return str(profile["name"]) if profile else "new profile"


def _review_step(
    request: Request,
    draft: new_run.Draft,
    profile: Row | None,
    choices: Choices,
    notice: str = "",
) -> HTMLResponse:
    lock = new_run.update_lock(profile)
    if profile is None or lock:
        draft = replace(draft, mode="new")
    image = new_run.resolve_image(choices.images, draft.image)
    runner = next((r for r in choices.runners if r["id"] == draft.runner), None)
    edited = draft.edited(profile)
    return _dialog(
        request,
        3,
        draft,
        profile=profile,
        lock=lock,
        saves=profile is None or bool(edited),
        changes=new_run.changes(draft, profile, choices.policies),
        image_label=new_run.image_label(image) if image else "no registered image",
        image_auto=image is not None and draft.image == new_run.AUTO,
        runner_label=runner["name"] if runner else new_run.AUTO,
        profile_label=_profile_label(draft, profile),
        agent_label=harness_name(draft.values["harness"]),
        notice=notice,
    )


@router.get("/runs/new", response_class=HTMLResponse)
async def new_run_dialog(
    request: Request, q: Annotated[str, Query(max_length=128)] = ""
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        profiles = await api.profiles(q or None)
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    listing = request.headers.get("HX-Target") == PROFILE_LIST
    template = "partials/new_run_profiles.html" if listing else ""
    return _profile_step(request, new_run.Draft.fresh(), profiles, q, template)


@router.post("/runs/new/profile", response_class=HTMLResponse)
async def new_run_profile(request: Request) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    draft = new_run.Draft.of(await _form(request))
    try:
        profiles = await api.profiles()
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    return _profile_step(request, draft, profiles, back=True)


@router.post("/runs/new/configure", response_class=HTMLResponse)
async def new_run_configure(request: Request) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    form = await _form(request)
    draft = new_run.Draft.of(form)
    try:
        profile = await _profile(api, draft)
        choices = await api.choices()
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    if "cpu" not in form:
        draft = draft.based_on(profile)
    return _configure_step(request, draft, profile, choices)


@router.post("/runs/new/review", response_class=HTMLResponse)
async def new_run_review(request: Request) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    draft = new_run.Draft.of(await _form(request))
    try:
        profile = await _profile(api, draft)
        choices = await api.choices()
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    try:
        new_run.run_spec_of(draft.values)
    except new_run.FormError as err:
        return _configure_step(request, draft, profile, choices, notice=str(err))
    return _review_step(request, draft, profile, choices)


async def _save(api: ApiClient, draft: new_run.Draft, profile: Row | None) -> str:
    spec = new_run.run_spec_of(draft.values)
    if profile is not None and not draft.edited(profile):
        return str(profile["id"])
    if profile is not None and draft.mode == "update":
        await api.update_profile(profile["id"], spec)
        return str(profile["id"])
    if not draft.name:
        raise new_run.FormError("a new profile needs a name")
    saved = await api.create_profile(draft.name, spec)
    return str(saved["id"])


# Every write carries the dialog's key and replays, so a second submit lands on the same Run.
@router.post("/runs/new", response_class=HTMLResponse)
async def new_run_submit(request: Request) -> Response:
    api: ApiClient = request.app.state.api
    draft = new_run.Draft.of(await _form(request))
    try:
        profile = await _profile(api, draft)
        choices = await api.choices()
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    image = new_run.resolve_image(choices.images, draft.image)
    try:
        if image is None:
            raise new_run.FormError("no registered image to run")
        profile_id = await _save(api, draft, profile)
        runner = None if draft.runner == new_run.AUTO else draft.runner
        ref = {"id": image["id"], "digest": image["digest"]}
        await api.run_from_profile(profile_id, ref, runner, draft.key)
    except (ApiError, new_run.FormError) as err:
        return _review_step(request, draft, profile, choices, notice=str(err))
    if wants_fragment(request):
        return Response(headers={"HX-Redirect": "/runs"})
    return RedirectResponse("/runs", status_code=303)


def _detail_row(detail: RunDetail, now: int) -> RunDetailRow:
    return run_detail(
        detail.run,
        detail.events,
        detail.runner,
        detail.policies,
        detail.images,
        detail.profile,
        detail.model,
        now,
    )


def _merge_context(detail: RunDetail, now: int) -> changes.Context:
    run = detail.run
    decided = [row for row in detail.events if row["event"] == "merge_decided"]
    vms = [row["vm_id"] for row in detail.events if row.get("vm_id")]
    mount = (detail.policies.get("mount") or {}).get("document") or {}
    roots = [m["host_path"] for m in mount.get("mounts", []) if m["guest_path"] == mount["workdir"]]
    return changes.Context(
        run_id=run["id"],
        workspace=run["workspace"] or "",
        runner=run["runner"]["name"] if run["runner"] else "",
        runner_id=run["runner"]["id"] if run["runner"] else None,
        vm_id=vms[-1] if vms else None,
        decided=decided[-1] if decided else None,
        now=now,
        host_root=roots[0].rstrip("/") if roots else "",
    )


def _changes(
    detail: RunDetail,
    now: int,
    shown: changes.Filter,
    entry: int | None,
    ask: changes.Asked | None = None,
    error: str | None = None,
) -> changes.Changes | None:
    if detail.merge is None:
        return None
    ctx = _merge_context(detail, now)
    banner = changes.banner(
        detail.merge, detail.run["spec"]["merge"]["policy"], ctx.workspace, ctx.runner, now
    )
    return changes.changes(detail.merge, shown, entry, banner, ctx, ask, error)


def _point_changes(
    detail: RunDetail,
    point: Row,
    now: int,
    shown: changes.Filter,
    entry: int | None,
    ask: changes.Asked | None = None,
    error: str | None = None,
) -> changes.Changes:
    ctx = replace(_merge_context(detail, now), checkpoint=point["seq"])
    banner = checkpoints.banner(point, detail.run, ctx.workspace, ctx.runner, now)
    return changes.changes(point, shown, entry, banner, ctx, ask, error)


# The final merge is the Changes tab once there is one; before that, the checkpoint asked for,
# the open one, or the last.
def _wants_point(detail: RunDetail, tab: Tab, seq: int | None) -> Row | None:
    if tab != "changes" or (seq is None and detail.merge is not None):
        return None
    return checkpoints.shown(detail.checkpoints, seq)


def _shown_tab(
    tab: Tab, diff: changes.Changes | None, closed: object, rows: list[Row], run: Row
) -> Tab:
    if tab == "changes" and diff is None and closed is None:
        return "overview"
    if tab == "browser" and browser.policy_of(run) is None:
        return "overview"
    return "overview" if tab == "grants" and not rows else tab


def _changes_label(detail: RunDetail, diff: changes.Changes | None) -> str | None:
    if diff is not None:
        return diff.label
    point = checkpoints.shown(detail.checkpoints, None)
    return None if point is None else f"Changes · checkpoint {point['seq']}"


async def _run_panel(
    request: Request,
    run_id: str,
    now: int,
    tab: Tab,
    kind: events.Kind = "all",
    shown: changes.Filter = "all",
    entry: int | None = None,
    ask: changes.Asked | None = None,
    error: str | None = None,
    network: Network = ("all", gates.PAGE, None),
    shell_view: ShellView | None = None,
    model_view: ModelView | None = None,
    mcp_view: McpView | None = None,
    seq: int | None = None,
    grant_error: str = "",
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        detail = await api.run_detail(run_id)
        settings = await api.grant_settings() if tab == "grants" else None
        wanted = _wants_point(detail, tab, seq)
        point = await api.checkpoint(run_id, wanted["seq"]) if wanted is not None else None
        other = shell_view or model_view or mcp_view
        on_network = tab == "gates" and other is None
        network_view = await _network(api, detail.run, network) if on_network else None
        shell_gate = await _shell(api, detail.run, shell_view) if shell_view else None
        model_gate = await _model_gate(api, detail.run, model_view) if model_view else None
        mcp_gate = await _mcp_gate(api, detail.run, mcp_view, now) if mcp_view else None
        held = tab == "overview" and detail.run["mcp_document"] is not None
        mcp = await _mcp_card(api, detail.run) if held else None
        peers = tab == "overview" and run_a2a.holds(detail.run)
        a2a = run_a2a.card(await api.run_a2a(run_id), now) if peers else None
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    closed = None
    if point is None:
        diff = _changes(detail, now, shown, entry, ask, error)
    elif point["status"] == "waiting" and point["entries"] is not None:
        diff = _point_changes(detail, point, now, shown, entry, ask, error)
    else:
        diff = None
        ctx = _merge_context(detail, now)
        banner = checkpoints.banner(point, detail.run, ctx.workspace, ctx.runner, now)
        closed = checkpoints.closed(point, banner)
    current = point["seq"] if point is not None else None
    return render(
        request,
        PAGES["runs"],
        template="run_overlay.html" if wants_fragment(request) else "run_overlay_page.html",
        run=_detail_row(detail, now),
        tab=_shown_tab(tab, diff, closed, detail.grants, detail.run),
        diff=diff,
        closed=closed,
        changes_label=closed.label if closed is not None else _changes_label(detail, diff),
        history=checkpoints.history(run_id, detail.checkpoints, current, now),
        history_note=checkpoints.HISTORY_NOTE,
        left_before_note=changes.LEFT_BEFORE_NOTE,
        merge_now=checkpoints.merge_now(
            detail.run, detail.policies, detail.images, detail.checkpoints
        ),
        on_merge=changes.ON_MERGE,
        on_conflict=changes.ON_CONFLICT,
        conflict_notes=changes.CONFLICT_NOTES,
        report_note=changes.REPORT_NOTE,
        where_note=changes.WHERE_NOTE,
        list_note=changes.LIST_NOTE,
        content_note=changes.CONTENT_NOTE,
        hex_note=changes.HEX_NOTE,
        entry_note=changes.ENTRY_NOTE,
        sensitive_note=changes.SENSITIVE_NOTE,
        rejected_note=changes.REJECTED_NOTE,
        terminal=terminal_view(request, run_id, shown_status(detail.run)),
        browser=browser.view(run_id, shown_status(detail.run))
        if browser.policy_of(detail.run)
        else None,
        log_kinds=LOG_KINDS,
        log_kind=kind,
        log_rows=events.log_rows(detail.events, detail.runners, kind),
        network=network_view,
        shell_gate=shell_gate,
        model_gate=model_gate,
        mcp_gate=mcp_gate,
        mcp=mcp,
        a2a=a2a,
        grants_label=grant_views.label(detail.grants),
        grants_pending=grant_views.pending(detail.grants),
        grants=grant_views.grants(detail.run, detail.grants, settings, now, grant_error)
        if settings is not None
        else None,
    )


async def _mcp_card(api: ApiClient, run: Row) -> run_mcp.McpCard:
    gate, policies = await asyncio.gather(api.run_gate(run["id"], "mcp"), api.policies("mcp"))
    return run_mcp.card(run, gate, {policy["id"]: policy for policy in policies})


async def _mcp_gate(api: ApiClient, run: Row, view: McpView, now: int) -> gates.Mcp:
    decision, limit = view
    run_id = run["id"]
    secrets = decision == "secrets"
    gate, rows, trail, policies = await asyncio.gather(
        api.run_gate(run_id, "mcp"),
        api.gate_trail(
            run_id,
            ("mcp_call",),
            limit,
            gates.MCP_DECISIONS[decision],
            "secrets" if secrets else None,
        ),
        api.gate_trail(run_id, gates.MCP_EVENTS, gates.MOST),
        api.policies("mcp"),
    )
    reads = await api.gate_trail(run_id, ("secret_read",), limit) if secrets else []
    kept = {policy["id"]: policy for policy in policies}
    return gates.mcp(run, gate, rows, trail, kept, decision, limit, now, reads)


async def _policy_name(api: ApiClient, policy_id: str | None) -> str:
    found = await api.kept_policy(policy_id) if policy_id else None
    return new_run.policy_name(found) if found else policy_id or ""


async def _network(api: ApiClient, run: Row, network: Network) -> gates.Network:
    decision, limit, host = network
    gate, rows = await asyncio.gather(
        api.run_gate(run["id"], "network"),
        api.gate_trail(run["id"], gates.EVENTS[decision], limit),
    )
    view = gates.network(run, gate, rows, decision, limit, host)
    return replace(view, policy_name=await _policy_name(api, view.policy_id))


async def _shell(api: ApiClient, run: Row, shell: ShellView) -> gates.Shell:
    decision, limit = shell
    gate, rows = await asyncio.gather(
        api.run_gate(run["id"], "shell"),
        api.gate_trail(run["id"], gates.SHELL_EVENTS[decision], limit),
    )
    view = gates.shell(run, gate, rows, decision, limit)
    return replace(view, policy_name=await _policy_name(api, view.policy_id))


async def _model_gate(api: ApiClient, run: Row, model: ModelView) -> gates.Model:
    decision, limit = model
    gate, rows = await asyncio.gather(
        api.run_gate(run["id"], "model"),
        api.gate_trail(run["id"], ("model_call",), limit, gates.MODEL_DECISIONS[decision]),
    )
    view = gates.model(run, gate, rows, decision, limit)
    return replace(view, policy_name=await _policy_name(api, view.policy_id))


# Declared after /runs/new, which this path would otherwise take for a run id.
@router.get("/runs/{run_id}", response_class=HTMLResponse)
async def run(request: Request, run_id: str, now: NowDep) -> HTMLResponse:
    return await _run_panel(request, run_id, now, "overview")


@router.get("/runs/{run_id}/terminal", response_class=HTMLResponse)
async def run_terminal(
    request: Request, run_id: str, now: NowDep, window: bool = False
) -> HTMLResponse:
    if not window:
        return await _run_panel(request, run_id, now, "terminal")
    api: ApiClient = request.app.state.api
    try:
        detail = await api.run_detail(run_id)
    except ApiError as err:
        return failed(request, PAGES["runs"], err)
    return render(
        request,
        PAGES["runs"],
        template="run_terminal_window.html",
        run=_detail_row(detail, now),
        terminal=terminal_view(request, run_id, shown_status(detail.run)),
    )


@router.get("/runs/{run_id}/browser", response_class=HTMLResponse)
async def run_browser(request: Request, run_id: str, now: NowDep) -> HTMLResponse:
    return await _run_panel(request, run_id, now, "browser")


@router.get("/runs/{run_id}/logs", response_class=HTMLResponse)
async def run_logs(
    request: Request, run_id: str, now: NowDep, kind: events.Kind = "all"
) -> HTMLResponse:
    return await _run_panel(request, run_id, now, "logs", kind)


@router.get("/runs/{run_id}/gates", response_class=HTMLResponse)
async def run_gates(
    request: Request,
    run_id: str,
    now: NowDep,
    decision: gates.Decision = "all",
    limit: Annotated[int, Query(ge=1, le=gates.MOST)] = gates.PAGE,
    host: Annotated[str | None, Query(max_length=253)] = None,
) -> HTMLResponse:
    return await _run_panel(request, run_id, now, "gates", network=(decision, limit, host))


@router.get("/runs/{run_id}/gates/shell", response_class=HTMLResponse)
async def run_gates_shell(
    request: Request,
    run_id: str,
    now: NowDep,
    decision: gates.Decision = "all",
    limit: Annotated[int, Query(ge=1, le=gates.MOST)] = gates.PAGE,
) -> HTMLResponse:
    return await _run_panel(request, run_id, now, "gates", shell_view=(decision, limit))


@router.get("/runs/{run_id}/gates/model", response_class=HTMLResponse)
async def run_gates_model(
    request: Request,
    run_id: str,
    now: NowDep,
    decision: gates.Decision = "all",
    limit: Annotated[int, Query(ge=1, le=gates.MOST)] = gates.PAGE,
) -> HTMLResponse:
    return await _run_panel(request, run_id, now, "gates", model_view=(decision, limit))


@router.get("/runs/{run_id}/gates/mcp", response_class=HTMLResponse)
async def run_gates_mcp(
    request: Request,
    run_id: str,
    now: NowDep,
    decision: gates.McpDecision = "all",
    limit: Annotated[int, Query(ge=1, le=gates.MOST)] = gates.PAGE,
) -> HTMLResponse:
    return await _run_panel(request, run_id, now, "gates", mcp_view=(decision, limit))


@router.get("/runs/{run_id}/grants", response_class=HTMLResponse)
async def run_grants(request: Request, run_id: str, now: NowDep) -> HTMLResponse:
    return await _run_panel(request, run_id, now, "grants")


GrantPath = Annotated[str, Path(pattern=r"^grant_[0-9a-f]{32}$")]


# A refusal redraws the tab with the api's words; the tab is then what the api holds now.
@router.post("/runs/{run_id}/grants/{grant_id}/{action}", response_class=HTMLResponse)
async def decide_grant(
    request: Request, run_id: str, grant_id: GrantPath, action: grant_views.Action, now: NowDep
) -> Response:
    api: ApiClient = request.app.state.api
    fields = await _form(request)
    mode = fields.get("mode")
    if action == "allow" and mode not in grant_views.MODES:
        return await _run_panel(request, run_id, now, "grants", grant_error="Pick how long.")
    try:
        await api.decide_grant(run_id, grant_id, action, mode)
    except ApiError as err:
        return await _run_panel(request, run_id, now, "grants", grant_error=str(err))
    if wants_fragment(request):
        return await _run_panel(request, run_id, now, "grants")
    return _moved(request, f"/runs/{run_id}/grants")


@router.get("/runs/{run_id}/changes", response_class=HTMLResponse)
async def run_changes(
    request: Request,
    run_id: str,
    now: NowDep,
    change: changes.Filter = "all",
    entry: Annotated[int | None, Query(ge=0)] = None,
) -> HTMLResponse:
    ask = changes.asked(request.query_params.multi_items())
    return await _run_panel(request, run_id, now, "changes", shown=change, entry=entry, ask=ask)


async def _merge_confirm(
    request: Request, run_id: str, now: int, nothing: bool, seq: int | None = None
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        detail = await api.run_detail(run_id)
        point = await api.checkpoint(run_id, seq) if seq is not None else None
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    diff = detail.merge if seq is None else point
    if diff is None or (point is not None and point["status"] != "waiting"):
        return await _run_panel(request, run_id, now, "changes", seq=seq)
    ask = changes.asked(request.query_params.multi_items())
    chosen = changes.selection(diff, ask)
    ctx = replace(_merge_context(detail, now), checkpoint=seq)
    view = f"{ctx.base}/changes" if seq is None else ctx.base
    back = f"{view}?{chosen.query()}"
    if nothing:
        asked = (
            confirm.merge_nothing(run_id, ctx.workspace, diff, back)
            if seq is None
            else confirm.reject_checkpoint(run_id, seq, ctx.workspace, diff, back)
        )
    else:
        asked = confirm.merge(run_id, ctx.workspace, diff, chosen, back, f"{ctx.base}/merge")
    return render(
        request,
        PAGES["runs"],
        template="run_confirm_overlay.html" if wants_fragment(request) else "run_confirm_page.html",
        run=_detail_row(detail, now),
        confirm=asked,
    )


@router.get("/runs/{run_id}/merge", response_class=HTMLResponse)
async def merge_confirm(request: Request, run_id: str, now: NowDep) -> HTMLResponse:
    return await _merge_confirm(request, run_id, now, nothing=False)


@router.get("/runs/{run_id}/merge/reject", response_class=HTMLResponse)
async def reject_confirm(request: Request, run_id: str, now: NowDep) -> HTMLResponse:
    return await _merge_confirm(request, run_id, now, nothing=True)


# A refused selection comes back with the api's words; a stale one reloads the tab as it is now.
async def _decided(
    request: Request,
    run_id: str,
    now: int,
    ask: changes.Asked,
    err: ApiError | None,
    seq: int | None = None,
) -> Response:
    if err is not None and err.status == HTTPStatus.UNPROCESSABLE_ENTITY:
        return await _run_panel(request, run_id, now, "changes", ask=ask, error=str(err), seq=seq)
    if err is not None and err.status != HTTPStatus.CONFLICT:
        return failed_overlay(request, PAGES["runs"], err)
    if wants_fragment(request):
        return await _run_panel(request, run_id, now, "changes", seq=seq)
    view = f"/runs/{run_id}/changes" if seq is None else f"/runs/{run_id}/checkpoints/{seq}"
    return RedirectResponse(view, status_code=303)


@router.post("/runs/{run_id}/merge", response_class=HTMLResponse)
async def merge_run(request: Request, run_id: str, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    ask = replace(changes.asked(await _body(request, MAX_DECISION_BYTES)), touched=True)
    try:
        await api.decide_merge(run_id, list(ask.paths), dict(ask.resolutions))
    except ApiError as err:
        return await _decided(request, run_id, now, ask, err)
    return await _decided(request, run_id, now, ask, None)


@router.post("/runs/{run_id}/merge/reject", response_class=HTMLResponse)
async def reject_run(request: Request, run_id: str, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    try:
        await api.reject_merge(run_id)
    except ApiError as err:
        return await _decided(request, run_id, now, changes.Asked(), err)
    return await _decided(request, run_id, now, changes.Asked(), None)


@router.get("/runs/{run_id}/checkpoints/{seq}", response_class=HTMLResponse)
async def run_checkpoint(
    request: Request,
    run_id: str,
    seq: Annotated[int, Path(ge=1)],
    now: NowDep,
    change: changes.Filter = "all",
    entry: Annotated[int | None, Query(ge=0)] = None,
) -> HTMLResponse:
    ask = changes.asked(request.query_params.multi_items())
    return await _run_panel(
        request, run_id, now, "changes", shown=change, entry=entry, ask=ask, seq=seq
    )


@router.get("/runs/{run_id}/checkpoints/{seq}/merge", response_class=HTMLResponse)
async def checkpoint_merge_confirm(
    request: Request, run_id: str, seq: Annotated[int, Path(ge=1)], now: NowDep
) -> HTMLResponse:
    return await _merge_confirm(request, run_id, now, nothing=False, seq=seq)


@router.get("/runs/{run_id}/checkpoints/{seq}/merge/reject", response_class=HTMLResponse)
async def checkpoint_reject_confirm(
    request: Request, run_id: str, seq: Annotated[int, Path(ge=1)], now: NowDep
) -> HTMLResponse:
    return await _merge_confirm(request, run_id, now, nothing=True, seq=seq)


@router.post("/runs/{run_id}/checkpoints/{seq}/merge", response_class=HTMLResponse)
async def merge_checkpoint(
    request: Request, run_id: str, seq: Annotated[int, Path(ge=1)], now: NowDep
) -> Response:
    api: ApiClient = request.app.state.api
    ask = replace(changes.asked(await _body(request, MAX_DECISION_BYTES)), touched=True)
    try:
        await api.decide_checkpoint(run_id, seq, list(ask.paths), dict(ask.resolutions))
    except ApiError as err:
        return await _decided(request, run_id, now, ask, err, seq)
    return await _decided(request, run_id, now, ask, None, seq)


@router.post("/runs/{run_id}/checkpoints/{seq}/merge/reject", response_class=HTMLResponse)
async def reject_checkpoint(
    request: Request, run_id: str, seq: Annotated[int, Path(ge=1)], now: NowDep
) -> Response:
    api: ApiClient = request.app.state.api
    try:
        await api.reject_checkpoint(run_id, seq)
    except ApiError as err:
        return await _decided(request, run_id, now, changes.Asked(), err, seq)
    return await _decided(request, run_id, now, changes.Asked(), None, seq)


@router.get("/runs/{run_id}/checkpoint", response_class=HTMLResponse)
async def checkpoint_confirm(request: Request, run_id: str, now: NowDep) -> HTMLResponse:
    return await _confirm(request, run_id, now, "checkpoint")


# The new checkpoint is what the Changes tab shows next, whatever its state.
@router.post("/runs/{run_id}/checkpoint", response_class=HTMLResponse)
async def request_checkpoint(request: Request, run_id: str, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    try:
        point = await api.request_checkpoint(run_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    if wants_fragment(request):
        return await _run_panel(request, run_id, now, "changes", seq=point["seq"])
    return RedirectResponse(f"/runs/{run_id}/checkpoints/{point['seq']}", status_code=303)


@router.get("/runs/{run_id}/logs/export")
async def run_logs_export(request: Request, run_id: str) -> Response:
    api: ApiClient = request.app.state.api
    try:
        rows = await api.run_events(run_id)
    except ApiError as err:
        return failed(request, PAGES["runs"], err)
    return Response(
        json.dumps(rows, indent=2),
        media_type="application/json",
        headers=attachment(f"{run_id}-events.json"),
    )


@router.get("/runs/{run_id}/terminal/log")
async def run_terminal_log(request: Request, run_id: str) -> Response:
    api: ApiClient = request.app.state.api
    try:
        log = await api.console_log(run_id)
    except ApiError as err:
        return failed(request, PAGES["runs"], err)
    return Response(
        log,
        media_type="text/plain",
        headers=attachment(f"{run_id}-console.log"),
    )


async def _until_disconnect(websocket: WebSocket, outbox: "asyncio.Queue[bytes | str]") -> None:
    while (message := await websocket.receive())["type"] != "websocket.disconnect":
        frame = message.get("text")
        if frame is None:
            frame = message.get("bytes")
        if frame is not None:
            if outbox.full():
                await websocket.close(status.WS_1008_POLICY_VIOLATION, "the browser sends too fast")
                return
            outbox.put_nowait(frame)


async def _relay(websocket: WebSocket, frames: AsyncIterator[bytes | str]) -> None:
    async for frame in frames:
        if isinstance(frame, str):
            await websocket.send_text(frame)
        else:
            await websocket.send_bytes(frame)
    await websocket.close()


@router.websocket("/runs/{run_id}/terminal/ws")
async def run_terminal_stream(websocket: WebSocket, run_id: str) -> None:
    await websocket.accept()
    outbox: asyncio.Queue[bytes | str] = asyncio.Queue(OUTBOX_FRAMES)
    await _pipe(websocket, websocket.app.state.api.attach(run_id, outbox), outbox)


# Frames and the operator's input pass through memory only; neither is logged here.
@router.websocket("/runs/{run_id}/browser/ws")
async def run_browser_stream(websocket: WebSocket, run_id: str) -> None:
    await websocket.accept()
    outbox: asyncio.Queue[bytes | str] = asyncio.Queue(OUTBOX_FRAMES)
    await _pipe(websocket, websocket.app.state.api.browser(run_id, outbox), outbox)


async def _pipe(
    websocket: WebSocket,
    frames: AsyncIterator[bytes | str],
    outbox: "asyncio.Queue[bytes | str]",
) -> None:
    relay = asyncio.create_task(_relay(websocket, frames))
    listener = asyncio.create_task(_until_disconnect(websocket, outbox))
    try:
        await asyncio.wait({relay, listener}, return_when=asyncio.FIRST_COMPLETED)
        if relay.done() and (err := relay.exception()) is not None:
            error_id = uuid4().hex
            log.warning("socket relay failed %s", error_id, exc_info=err)
            await websocket.close(status.WS_1011_INTERNAL_ERROR, f"relay failed (error {error_id})")
    finally:
        relay.cancel()
        listener.cancel()


# A range the api could not read comes with a code; the pane shows the web's sentence for it.
async def _worded(frames: AsyncIterator[bytes | str]) -> AsyncIterator[bytes | str]:
    async for frame in frames:
        if isinstance(frame, str):
            with suppress(ValueError):
                reply = json.loads(frame)
                if isinstance(reply, dict) and isinstance(reply.get("error"), str):
                    reply["error"] = REFUSALS.get(reply["error"], REFUSALS["runner_failed"])
                    frame = json.dumps(reply)
        yield frame


# The ranges the pane asks for, relayed to the api under a credential the page never sees.
@router.websocket("/runs/{run_id}/changes/{index}/content/ws")
async def run_content_stream(websocket: WebSocket, run_id: str, index: int) -> None:
    await websocket.accept()
    outbox: asyncio.Queue[bytes | str] = asyncio.Queue(OUTBOX_FRAMES)
    await _pipe(websocket, _worded(websocket.app.state.api.content(run_id, index, outbox)), outbox)


@router.websocket("/runs/{run_id}/checkpoints/{seq}/changes/{index}/content/ws")
async def checkpoint_content_stream(
    websocket: WebSocket, run_id: str, seq: int, index: int
) -> None:
    await websocket.accept()
    outbox: asyncio.Queue[bytes | str] = asyncio.Queue(OUTBOX_FRAMES)
    api: ApiClient = websocket.app.state.api
    await _pipe(websocket, _worded(api.checkpoint_content(run_id, seq, index, outbox)), outbox)


def _reopen(request: Request, run_id: str) -> Response:
    if wants_fragment(request):
        return Response(headers={"HX-Redirect": f"/runs/{run_id}"})
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


async def _confirm(request: Request, run_id: str, now: int, ask: str) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        detail = await api.run_detail(run_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    row = _detail_row(detail, now)
    asks = {"stop": confirm.stop, "delete": confirm.delete}
    if ask == "checkpoint":
        merge_now = checkpoints.merge_now(
            detail.run, detail.policies, detail.images, detail.checkpoints
        )
        if merge_now is None or not merge_now.ready:
            return await _run_panel(request, run_id, now, "overview")
        workspace = detail.run["workspace"] or ""
        asked = confirm.checkpoint(row, workspace)
    else:
        asked = asks[ask](row) if ask in asks else confirm.rerun(row, uuid4().hex)
    return render(
        request,
        PAGES["runs"],
        template="run_confirm_overlay.html" if wants_fragment(request) else "run_confirm_page.html",
        run=row,
        confirm=asked,
    )


McpSource = Annotated[run_mcp.Source, Query()]


def _mcp_dialog(request: Request, partial: str, **context: object) -> HTMLResponse:
    return render(
        request,
        PAGES["runs"],
        None,
        template="run_mcp_overlay.html" if wants_fragment(request) else "run_mcp_page.html",
        partial=f"partials/{partial}",
        **context,
    )


async def _change_mcp(
    request: Request,
    run_id: str,
    now: int,
    source: run_mcp.Source,
    fields: dict[str, str] | None = None,
    notice: str = "",
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        run, policies, choices = await asyncio.gather(
            api.run(run_id), api.policies("mcp"), _mcp_choices(api, now)
        )
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    held = run_mcp.held_id(run)
    names = {policy["id"]: policy.get("name") or "" for policy in policies}
    held_rules = (run["mcp_document"] or {"rules": []})["rules"]
    if fields is None:
        form = run_mcp.edit_form(run["mcp_document"] or {"rules": []})
        folded, keep, save_name = len(form.items("rules")), "temporary", ""
        fields = {"held": str(folded)}
    else:
        form, folded, keep, save_name = run_mcp.read_dialog(fields)
        if fields.get("step", "").partition(":")[0] in ("add", "drop"):
            form = form.stepped(fields["step"])
    picked = fields.get("policy_id") or held or ""
    query = fields.get("q", "")
    stored = {policy["id"]: policy for policy in policies}
    gets = None
    if source == "stored" and picked in stored:
        gets = run_mcp.gets(held_rules, stored[picked]["document"]["rules"])
    return _mcp_dialog(
        request,
        "run_mcp_change.html",
        run=run,
        tone=STATUS_TONE[run["status"]],
        held=run_mcp.label(held, names),
        held_id=held,
        source=source,
        form=form,
        folded=folded,
        unfolded=folded == 0,
        held_count=fields.get("held", "0"),
        keep=keep,
        save_name=save_name,
        query=query,
        choices=run_mcp.stored_choices(policies, held, picked, query),
        gets=gets,
        effects=documents.EFFECTS,
        notice=notice,
        **choices,
    )


@router.get("/runs/{run_id}/mcp", response_class=HTMLResponse)
async def change_mcp_dialog(
    request: Request, run_id: str, now: NowDep, source: McpSource = "edit"
) -> HTMLResponse:
    return await _change_mcp(request, run_id, now, source)


# A step or a pick redraws the dialog; Review change answers with the confirm, nothing is sent.
@router.post("/runs/{run_id}/mcp", response_class=HTMLResponse)
async def change_mcp_step(request: Request, run_id: str, now: NowDep) -> HTMLResponse:
    fields = await _form(request)
    source: run_mcp.Source = "stored" if fields.get("source") == "stored" else "edit"
    if fields.get("step") != "review":
        return await _change_mcp(request, run_id, now, source, fields)
    return await _confirm_mcp(request, run_id, now, fields)


async def _confirm_mcp(
    request: Request, run_id: str, now: int, fields: dict[str, str], notice: str = ""
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    source: run_mcp.Source = "stored" if fields.get("source") == "stored" else "edit"
    try:
        run, policies = await asyncio.gather(api.run(run_id), api.policies("mcp"))
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    names = {policy["id"]: policy.get("name") or "" for policy in policies}
    stored = {policy["id"]: policy for policy in policies}
    held_rules = (run["mcp_document"] or {"rules": []})["rules"]
    try:
        body = run_mcp.change_body(fields)
        if source == "stored" and body["policy_id"] not in stored:
            raise new_run.FormError("pick a stored mcp policy")
    except new_run.FormError as err:
        return await _change_mcp(request, run_id, now, source, fields, str(err))
    if source == "stored":
        picked = body["policy_id"]
        rules, after, after_note = stored[picked]["document"]["rules"], "", "stored policy"
        after = run_mcp.label(picked, names)
    else:
        rules, after, after_note = body["document"]["rules"], "temporary", "this Run only"
        if body.get("save"):
            after, after_note = body.get("name") or "a new policy", "saved as a new policy"
    before = run_mcp.label(run_mcp.held_id(run), names)
    kept = [(name, value) for name, value in fields.items() if name != "step"]
    return _mcp_dialog(
        request,
        "run_mcp_confirm.html",
        confirm=run_mcp.confirm(run, held_rules, rules, before, after, after_note, kept),
        notice=notice,
    )


@router.post("/runs/{run_id}/mcp/apply", response_class=HTMLResponse)
async def change_mcp(request: Request, run_id: str, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    fields = await _form(request)
    try:
        await api.change_policy(run_id, run_mcp.change_body(fields))
    except (ApiError, new_run.FormError) as err:
        return await _confirm_mcp(request, run_id, now, fields, str(err))
    return _moved(request, f"/runs/{run_id}")


@router.get("/runs/{run_id}/stop", response_class=HTMLResponse)
async def stop_confirm(request: Request, run_id: str, now: NowDep) -> HTMLResponse:
    return await _confirm(request, run_id, now, "stop")


@router.get("/runs/{run_id}/delete", response_class=HTMLResponse)
async def run_delete_confirm(request: Request, run_id: str, now: NowDep) -> HTMLResponse:
    return await _confirm(request, run_id, now, "delete")


# The key is rendered with the confirm, so a double submit replays onto the same new Run.
@router.get("/runs/{run_id}/rerun", response_class=HTMLResponse)
async def rerun_confirm(request: Request, run_id: str, now: NowDep) -> HTMLResponse:
    return await _confirm(request, run_id, now, "rerun")


@router.post("/runs/{run_id}/stop", response_class=HTMLResponse)
async def stop_run(request: Request, run_id: str, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    try:
        await api.stop_run(run_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    if wants_fragment(request):
        return await run(request, run_id, now)
    return _reopen(request, run_id)


@router.post("/runs/{run_id}/suspend", response_class=HTMLResponse)
async def suspend_run(request: Request, run_id: str, now: NowDep) -> Response:
    return await _pause(request, run_id, now, request.app.state.api.suspend_run)


@router.post("/runs/{run_id}/resume", response_class=HTMLResponse)
async def resume_run(request: Request, run_id: str, now: NowDep) -> Response:
    return await _pause(request, run_id, now, request.app.state.api.resume_run)


async def _pause(
    request: Request, run_id: str, now: int, call: Callable[[str], Awaitable[Row]]
) -> Response:
    try:
        await call(run_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    if wants_fragment(request):
        return await run(request, run_id, now)
    return _reopen(request, run_id)


@router.post("/runs/{run_id}/delete", response_class=HTMLResponse)
async def delete_run(request: Request, run_id: str) -> Response:
    try:
        await request.app.state.api.delete_run(run_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    return _moved(request, "/runs")


@router.post("/runs/{run_id}/rerun", response_class=HTMLResponse)
async def rerun(request: Request, run_id: str) -> Response:
    api: ApiClient = request.app.state.api
    key = (await _form(request)).get("key") or uuid4().hex
    try:
        source = await api.run(run_id)
        created = await api.create_run(source["spec"], key)
    except ApiError as err:
        return failed_overlay(request, PAGES["runs"], err)
    return _reopen(request, created["id"])


# Search and filters narrow the table; the tiles always count the whole fleet.
@router.get("/runners", response_class=HTMLResponse)
async def runners(
    request: Request, now: NowDep, state: FleetQuery = "all", q: SearchQuery = ""
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        every = await api.runners()
    except ApiError as err:
        return failed(request, PAGES["runners"], err)
    return render(
        request,
        PAGES["runners"],
        fleet(every),
        template="partials/runners_body.html" if wants_fragment(request) else "runners.html",
        runners=runner_rows(pick(every, state, q), now),
        runner_filters=RUNNER_FILTERS,
        runner_columns=RUNNER_COLUMNS,
        runner_note=RUNNER_NOTE,
        state=state,
        query=q,
    )


RunnerTab = Literal["overview", "runs", "audit"]


# The popup a runner row opens. A plain request gets it inside the shell, so the
# popup is reachable without htmx and a link to it can be shared.
async def _runner_panel(
    request: Request,
    runner_id: str,
    now: int,
    tab: RunnerTab,
    scope: events.Scope = "all",
    run: str | None = None,
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        detail = await api.runner(runner_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["runners"], err)
    row = runner_detail(detail.runner, detail.runs, now)
    seqs = {found["id"]: found["seq"] for found in detail.runs}
    try:
        direct = direct_console(await api.direct_console(runner_id))
    except ApiError as err:
        log.warning("the direct console of %s is unknown: %s", runner_id, err)
        direct = []
    return render(
        request,
        PAGES["runners"],
        fleet(detail.fleet),
        template="runner_overlay.html" if wants_fragment(request) else "runner_overlay_page.html",
        runners=runner_rows(detail.fleet, now),
        runner_filters=RUNNER_FILTERS,
        runner_columns=RUNNER_COLUMNS,
        runner_note=RUNNER_NOTE,
        state="all",
        query="",
        runner=row,
        tab=tab,
        direct=direct,
        lease_note=LEASE_NOTE,
        status_tone=STATUS_TONE,
        scopes=events.SCOPES,
        scope=scope,
        audit_run=run if run in seqs else None,
        audit_label=f"#{seqs[run]}" if run in seqs else "All runs",
        audit_rows=events.runner_audit(
            detail.events, seqs, scope, run if run in seqs else None, now
        ),
    )


@router.get("/runners/{runner_id}", response_class=HTMLResponse)
async def runner(request: Request, runner_id: str, now: NowDep) -> HTMLResponse:
    return await _runner_panel(request, runner_id, now, "overview")


@router.get("/runners/{runner_id}/runs", response_class=HTMLResponse)
async def runner_runs(request: Request, runner_id: str, now: NowDep) -> HTMLResponse:
    return await _runner_panel(request, runner_id, now, "runs")


@router.get("/runners/{runner_id}/audit", response_class=HTMLResponse)
async def runner_audit(
    request: Request,
    runner_id: str,
    now: NowDep,
    scope: events.Scope = "all",
    run: Annotated[str, Query(max_length=64)] = "",
) -> HTMLResponse:
    return await _runner_panel(request, runner_id, now, "audit", scope, run or None)


@router.get("/runners/{runner_id}/audit/export")
async def runner_audit_export(request: Request, runner_id: str) -> Response:
    api: ApiClient = request.app.state.api
    try:
        rows = await api.events(runner_id, limit=1000)
    except ApiError as err:
        return failed(request, PAGES["runners"], err)
    return Response(
        json.dumps(rows, indent=2),
        media_type="application/json",
        headers=attachment(f"{runner_id}-audit.json"),
    )


DIRECT_NOTE = (
    "naos-cli attaches to the consoles of this runner's Runs over TLS, past the API. "
    "The API still authorizes each attach and records it."
)


def _direct_form(row: Row) -> dict[str, object]:
    fingerprint = row.get("fingerprint")
    return {
        "enabled": bool(row.get("enabled")),
        "address": row.get("address") or "",
        "port": row.get("port") or "",
        "fingerprint_note": f"Fingerprint \u00b7 sha256 {fingerprint} \u00b7 the runner's own "
        "certificate, which naos-cli pins"
        if fingerprint
        else "The runner makes its certificate once it is on; naos-cli pins its fingerprint.",
    }


async def _direct_dialog(
    request: Request, runner_id: str, now: int, form: dict[str, object], notice: str = ""
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        detail = await api.runner(runner_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["runners"], err)
    return render(
        request,
        PAGES["runners"],
        fleet(detail.fleet),
        template="direct_console_overlay.html"
        if wants_fragment(request)
        else "direct_console_page.html",
        runners=runner_rows(detail.fleet, now),
        runner_filters=RUNNER_FILTERS,
        runner_columns=RUNNER_COLUMNS,
        runner_note=RUNNER_NOTE,
        state="all",
        query="",
        runner_id=runner_id,
        runner_name=detail.runner["name"],
        direct=form,
        direct_note=DIRECT_NOTE,
        notice=notice,
    )


# Declared before the actions, whose path would otherwise take "direct-console" for one.
@router.get("/runners/{runner_id}/direct-console", response_class=HTMLResponse)
async def direct_console_dialog(request: Request, runner_id: str, now: NowDep) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        row = await api.direct_console(runner_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["runners"], err)
    return await _direct_dialog(request, runner_id, now, _direct_form(row))


@router.post("/runners/{runner_id}/direct-console", response_class=HTMLResponse)
async def change_direct_console(request: Request, runner_id: str, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    form = await _form(request)
    enabled = form.get("enabled") == "on"
    address = form.get("address", "").strip()[:253]
    port = form.get("port", "").strip()[:5]
    shown: dict[str, object] = {
        "enabled": enabled,
        "address": address,
        "port": port,
        "fingerprint_note": "",
    }
    if not port.isdigit():
        notice = "The port is a number, 1024 to 65535."
        return await _direct_dialog(request, runner_id, now, shown, notice)
    try:
        await api.set_direct_console(runner_id, enabled, address, int(port))
    except ApiError as err:
        return await _direct_dialog(request, runner_id, now, shown, str(err))
    target = f"/runners/{runner_id}"
    if wants_fragment(request):
        return Response(headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


RunnerAct = Literal["revoke", "drain"]
ASKS = {"revoke": confirm.revoke, "drain": confirm.drain}


# Declared after the tabs, whose paths this one would otherwise take for an action.
@router.get("/runners/{runner_id}/{act}", response_class=HTMLResponse)
async def runner_confirm(
    request: Request, runner_id: str, act: RunnerAct, now: NowDep
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        detail = await api.runner(runner_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["runners"], err)
    row = runner_detail(detail.runner, detail.runs, now)
    return render(
        request,
        PAGES["runners"],
        template="run_confirm_overlay.html" if wants_fragment(request) else "run_confirm_page.html",
        confirm=ASKS[act](row),
    )


@router.post("/runners/{runner_id}/{act}", response_class=HTMLResponse)
async def runner_act(request: Request, runner_id: str, act: RunnerAct) -> Response:
    api: ApiClient = request.app.state.api
    try:
        if act == "revoke":
            await api.revoke_runner(runner_id)
        else:
            await api.drain_runner(runner_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["runners"], err)
    target = f"/runners/{runner_id}"
    if wants_fragment(request):
        return Response(headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


@router.get("/overlay/close", response_class=HTMLResponse)
def close_overlay() -> HTMLResponse:
    return HTMLResponse("")


def _catalog(
    images: list[Row], now: int, usage: Usage = "all", query: str = ""
) -> dict[str, object]:
    return {
        "images": image_rows(pick_images(images, usage, query), now),
        "image_filters": IMAGE_FILTERS,
        "image_columns": IMAGE_COLUMNS,
        "image_note": IMAGE_NOTE,
        "state": usage,
        "query": query,
    }


# Search and filters narrow the table; the tiles always count the whole catalog.
@router.get("/images", response_class=HTMLResponse)
async def images(
    request: Request, now: NowDep, state: UsageQuery = "all", q: SearchQuery = ""
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        every = await api.images()
    except ApiError as err:
        return failed(request, PAGES["images"], err)
    return render(
        request,
        PAGES["images"],
        catalog(every),
        template="partials/images_body.html" if wants_fragment(request) else "images.html",
        **_catalog(every, now, state, q),
    )


async def _register_dialog(
    request: Request, now: int, entry: register.Draft, notice: str = ""
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        every = await api.images()
    except ApiError as err:
        return failed_overlay(request, PAGES["images"], err)
    return render(
        request,
        PAGES["images"],
        catalog(every),
        template="image_register_overlay.html"
        if wants_fragment(request)
        else "image_register_page.html",
        **_catalog(every, now),
        entry=entry,
        notice=notice,
        manifest_note=register.manifest_note(entry),
    )


# Declared before /images/{image_id}, which would otherwise take "register" for an id.
@router.get("/images/register", response_class=HTMLResponse)
async def register_dialog(request: Request, now: NowDep) -> HTMLResponse:
    return await _register_dialog(request, now, register.Draft())


@router.post("/images/register", response_class=HTMLResponse)
async def register_image(request: Request, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    form = await _form(request)
    entry = register.draft(form)
    # The browser posts the chosen manifest first, so the dialog can say what it read.
    if form.get("step") == "manifest":
        return await _register_dialog(request, now, entry)
    try:
        body = register.body(entry)
    except ValueError as err:
        return await _register_dialog(request, now, entry, str(err))
    try:
        created = await api.register_image(body)
    except ApiError as err:
        return await _register_dialog(request, now, entry, str(err))
    target = f"/images/{created['id']}"
    if wants_fragment(request):
        return Response(headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


ImageTab = Literal["overview", "agents", "runs", "audit"]


async def _image_panel(
    request: Request,
    image_id: str,
    now: int,
    tab: ImageTab,
    scope: events.ImageScope = "all",
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        detail = await api.image(image_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["images"], err)
    seqs = {found["id"]: found["seq"] for found in detail.runs}
    return render(
        request,
        PAGES["images"],
        catalog(detail.catalog),
        template="image_overlay.html" if wants_fragment(request) else "image_overlay_page.html",
        **_catalog(detail.catalog, now),
        image=image_detail(detail.image, detail.runs, now, detail.profiles),
        tab=tab,
        source_note=SOURCE_NOTE,
        scopes=events.IMAGE_SCOPES,
        scope=scope,
        audit_rows=events.image_audit(detail.events, seqs, scope, now),
    )


@router.get("/images/{image_id}", response_class=HTMLResponse)
async def image(request: Request, image_id: str, now: NowDep) -> HTMLResponse:
    return await _image_panel(request, image_id, now, "overview")


@router.get("/images/{image_id}/agents", response_class=HTMLResponse)
async def image_agents(request: Request, image_id: str, now: NowDep) -> HTMLResponse:
    return await _image_panel(request, image_id, now, "agents")


@router.get("/images/{image_id}/runs", response_class=HTMLResponse)
async def image_runs(request: Request, image_id: str, now: NowDep) -> HTMLResponse:
    return await _image_panel(request, image_id, now, "runs")


@router.get("/images/{image_id}/audit", response_class=HTMLResponse)
async def image_audit(
    request: Request, image_id: str, now: NowDep, scope: events.ImageScope = "all"
) -> HTMLResponse:
    return await _image_panel(request, image_id, now, "audit", scope)


def _image_delete_dialog(
    request: Request, detail: ImageDetail, now: int, refusal: str = ""
) -> HTMLResponse:
    return render(
        request,
        PAGES["images"],
        catalog(detail.catalog),
        template="image_delete_overlay.html"
        if wants_fragment(request)
        else "image_delete_page.html",
        **_catalog(detail.catalog, now),
        image=detail.image,
        refusal=refusal,
    )


# An image a run still boots is refused up front; the api decides again on the write.
@router.get("/images/{image_id}/delete", response_class=HTMLResponse)
async def image_delete_confirm(request: Request, image_id: str, now: NowDep) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        detail = await api.image(image_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["images"], err)
    refusal = image_busy_note(detail.image, detail.runs) if detail.image["runs_open"] else ""
    return _image_delete_dialog(request, detail, now, refusal)


@router.post("/images/{image_id}/delete", response_class=HTMLResponse)
async def delete_image(request: Request, image_id: str, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    try:
        detail = await api.image(image_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["images"], err)
    try:
        await api.delete_image(image_id)
    except ApiError as err:
        if err.status != 409:
            return failed_overlay(request, PAGES["images"], err)
        return _image_delete_dialog(request, detail, now, str(err))
    return _moved(request, "/images")


@router.get("/images/{image_id}/audit/export")
async def image_audit_export(request: Request, image_id: str) -> Response:
    api: ApiClient = request.app.state.api
    try:
        rows = await api.image_events(image_id, limit=1000)
    except ApiError as err:
        return failed(request, PAGES["images"], err)
    return Response(
        json.dumps(rows, indent=2),
        media_type="application/json",
        headers=attachment(f"{image_id}-audit.json"),
    )


def _shelf(
    every: list[Row], policies: list[Row], now: int, used: Used = "all", query: str = ""
) -> dict[str, object]:
    return {
        "profiles": profiles.profile_rows(profiles.pick_profiles(every, used, query), now),
        "profile_filters": PROFILE_FILTERS,
        "profile_columns": PROFILE_COLUMNS,
        "profile_note": PROFILE_NOTE,
        "state": used,
        "query": query,
    }


def _moved(request: Request, target: str) -> Response:
    if wants_fragment(request):
        return Response(headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


# Search and filters narrow the table; the tiles always count every profile and policy.
@router.get("/profiles", response_class=HTMLResponse)
async def profile_shelf(
    request: Request, now: NowDep, state: UsedQuery = "all", q: SearchQuery = ""
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        every, policies = await asyncio.gather(api.profiles(), api.policies())
    except ApiError as err:
        return failed(request, PAGES["profiles"], err)
    return render(
        request,
        PAGES["profiles"],
        profiles.shelf(every, policies),
        template="partials/profiles_body.html" if wants_fragment(request) else "profiles.html",
        **_shelf(every, policies, now, state, q),
    )


async def _profile_form(
    request: Request, now: int, form: profiles.Form, notice: str = ""
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        every, policies = await asyncio.gather(api.profiles(), api.policies())
    except ApiError as err:
        return failed_overlay(request, PAGES["profiles"], err)
    return render(
        request,
        PAGES["profiles"],
        profiles.shelf(every, policies),
        template="profile_form_overlay.html"
        if wants_fragment(request)
        else "profile_form_page.html",
        **_shelf(every, policies, now),
        form=form,
        gates=profiles.gate_fields(form, policies),
        merges=profiles.merge_options(form),
        harnesses=new_run.harness_options(form.values["harness"]),
        form_note=FORM_NOTE,
        gates_note=GATES_NOTE,
        notice=notice,
    )


# Declared before /profiles/{profile_id}, which would otherwise take "new" for an id.
@router.get("/profiles/new", response_class=HTMLResponse)
async def new_profile(request: Request, now: NowDep) -> HTMLResponse:
    return await _profile_form(request, now, profiles.new_form())


@router.post("/profiles/new", response_class=HTMLResponse)
async def create_profile(request: Request, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    fields = await _form(request)
    form = profiles.read_form("clone" if fields.get("mode") == "clone" else "new", fields)
    try:
        created = await api.create_profile(form.name, form.spec())
    except (ApiError, new_run.FormError) as err:
        return await _profile_form(request, now, form, str(err))
    return _moved(request, f"/profiles/{created['id']}")


ProfileTab = Literal["overview", "runs", "audit"]


async def _profile_panel(
    request: Request,
    profile_id: str,
    now: int,
    tab: ProfileTab,
    scope: events.ProfileScope = "all",
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        detail = await api.profile_detail(profile_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["profiles"], err)
    seqs = {found["id"]: found["seq"] for found in detail.runs}
    return render(
        request,
        PAGES["profiles"],
        profiles.shelf(detail.profiles, detail.policies),
        template="profile_overlay.html" if wants_fragment(request) else "profile_overlay_page.html",
        **_shelf(detail.profiles, detail.policies, now),
        profile=profiles.profile_detail(detail.profile, detail.runs, detail.policies, now),
        tab=tab,
        copy_note=COPY_NOTE,
        policies_note=POLICIES_NOTE,
        open_note=OPEN_NOTE,
        scopes=events.PROFILE_SCOPES,
        scope=scope,
        audit_rows=events.profile_audit(detail.events, seqs, scope, now),
    )


@router.get("/profiles/{profile_id}", response_class=HTMLResponse)
async def profile(request: Request, profile_id: str, now: NowDep) -> HTMLResponse:
    return await _profile_panel(request, profile_id, now, "overview")


@router.get("/profiles/{profile_id}/runs", response_class=HTMLResponse)
async def profile_runs(request: Request, profile_id: str, now: NowDep) -> HTMLResponse:
    return await _profile_panel(request, profile_id, now, "runs")


@router.get("/profiles/{profile_id}/audit", response_class=HTMLResponse)
async def profile_audit(
    request: Request, profile_id: str, now: NowDep, scope: events.ProfileScope = "all"
) -> HTMLResponse:
    return await _profile_panel(request, profile_id, now, "audit", scope)


@router.get("/profiles/{profile_id}/audit/export")
async def profile_audit_export(request: Request, profile_id: str) -> Response:
    api: ApiClient = request.app.state.api
    try:
        rows = await api.profile_events(profile_id, limit=1000)
    except ApiError as err:
        return failed(request, PAGES["profiles"], err)
    return Response(
        json.dumps(rows, indent=2),
        media_type="application/json",
        headers=attachment(f"{profile_id}-audit.json"),
    )


@router.get("/profiles/{profile_id}/edit", response_class=HTMLResponse)
async def edit_profile(request: Request, profile_id: str, now: NowDep) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        found = await api.profile(profile_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["profiles"], err)
    return await _profile_form(request, now, profiles.edit_form(found))


# The api refuses the write while a run from the profile is open; the form shows why.
@router.post("/profiles/{profile_id}/edit", response_class=HTMLResponse)
async def update_profile(request: Request, profile_id: str, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    try:
        found = await api.profile(profile_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["profiles"], err)
    form = profiles.read_form("edit", await _form(request), found)
    try:
        await api.update_profile(profile_id, form.spec())
    except (ApiError, new_run.FormError) as err:
        return await _profile_form(request, now, form, str(err))
    return _moved(request, f"/profiles/{profile_id}")


@router.get("/profiles/{profile_id}/clone", response_class=HTMLResponse)
async def clone_profile(request: Request, profile_id: str, now: NowDep) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        found = await api.profile(profile_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["profiles"], err)
    return await _profile_form(request, now, profiles.clone_form(found))


def _delete_dialog(request: Request, found: Row, refusal: str = "") -> HTMLResponse:
    return render(
        request,
        PAGES["profiles"],
        template="profile_delete_overlay.html"
        if wants_fragment(request)
        else "profile_delete_page.html",
        profile=found,
        refusal=refusal,
    )


# A profile a run still holds is refused up front; the api decides again on the write.
@router.get("/profiles/{profile_id}/delete", response_class=HTMLResponse)
async def delete_confirm(request: Request, profile_id: str) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        found, held = await asyncio.gather(
            api.profile(profile_id), api.runs(limit=100, profile=profile_id)
        )
    except ApiError as err:
        return failed_overlay(request, PAGES["profiles"], err)
    refusal = profiles.busy_note(found, held) if found["active_runs"] else ""
    return _delete_dialog(request, found, refusal)


@router.post("/profiles/{profile_id}/delete", response_class=HTMLResponse)
async def delete_profile(request: Request, profile_id: str) -> Response:
    api: ApiClient = request.app.state.api
    try:
        found = await api.profile(profile_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["profiles"], err)
    try:
        await api.delete_profile(profile_id)
    except ApiError as err:
        if err.status != 409:
            return failed_overlay(request, PAGES["profiles"], err)
        return _delete_dialog(request, found, str(err))
    return _moved(request, "/profiles")


SandboxQuery = Annotated[sandboxes.Used, Query()]
BranchQuery = Annotated[sandboxes.BranchState, Query()]
SandboxId = Annotated[str, Path(pattern=r"^[a-z][a-z0-9]*_[0-9a-f]{32}$")]
RunnerPath = Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
BranchKey = Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")]


@dataclass(frozen=True)
class SandboxShelf:
    profiles: list[Row]
    branches: list[Row]
    images: list[Row]
    policies: list[Row]
    runners: dict[str, str]


async def _sandbox_shelf(api: ApiClient) -> SandboxShelf:
    found, branches, images, policies, runners = await asyncio.gather(
        api.sandbox_profiles(), api.sandbox_branches(), api.images(), api.policies(), api.runners()
    )
    names = {runner["id"]: runner["name"] for runner in runners}
    return SandboxShelf(found, branches, images, policies, names)


def _sandbox_list(
    shelf: SandboxShelf,
    now: int,
    state: sandboxes.Used = "all",
    branch_state: sandboxes.BranchState = "all",
    query: str = "",
) -> dict[str, object]:
    shown = sandboxes.pick_profiles(shelf.profiles, shelf.branches, state, query)
    return {
        "sandboxes": sandboxes.sandbox_rows(
            shown, shelf.branches, shelf.images, shelf.policies, now
        ),
        "branches": sandboxes.branch_rows(
            sandboxes.pick_branches(shelf.branches, branch_state, ""), shelf.runners, now
        ),
        "sandbox_filters": SANDBOX_FILTERS,
        "sandbox_columns": SANDBOX_COLUMNS,
        "sandbox_note": SANDBOX_NOTE,
        "branch_filters": BRANCH_FILTERS,
        "branch_columns": BRANCH_COLUMNS,
        "branch_note": BRANCH_NOTE,
        "links": sandboxes.links,
        "state": state,
        "branch_state": branch_state,
        "query": query,
    }


def _sandbox_render(
    request: Request, shelf: SandboxShelf, now: int, overlay: str, page: str, **context: object
) -> HTMLResponse:
    return render(
        request,
        PAGES["sandboxes"],
        sandboxes.shelf(shelf.profiles, shelf.branches),
        template=overlay if wants_fragment(request) else page,
        **_sandbox_list(shelf, now),
        **context,
    )


# Search and filters narrow the tables; the tiles always count every profile and branch.
@router.get("/sandboxes", response_class=HTMLResponse)
async def sandbox_shelf(
    request: Request,
    now: NowDep,
    state: SandboxQuery = "all",
    branches: BranchQuery = "all",
    q: SearchQuery = "",
) -> HTMLResponse:
    try:
        shelf = await _sandbox_shelf(request.app.state.api)
    except ApiError as err:
        return failed(request, PAGES["sandboxes"], err)
    return render(
        request,
        PAGES["sandboxes"],
        sandboxes.shelf(shelf.profiles, shelf.branches),
        template="partials/sandboxes_body.html" if wants_fragment(request) else "sandboxes.html",
        **_sandbox_list(shelf, now, state, branches, q),
    )


async def _sandbox_form(
    request: Request, now: int, form: sandboxes.Form, notice: str = ""
) -> HTMLResponse:
    try:
        shelf = await _sandbox_shelf(request.app.state.api)
    except ApiError as err:
        return failed_overlay(request, PAGES["sandboxes"], err)
    return _sandbox_render(
        request,
        shelf,
        now,
        "sandbox_form_overlay.html",
        "sandbox_form_page.html",
        form=form,
        images=sandboxes.image_options(form, shelf.images),
        builds=sandboxes.network_options(form, "build", shelf.policies),
        runs=sandboxes.network_options(form, "run", shelf.policies),
        form_note=SANDBOX_FORM_NOTE,
        network_note=SANDBOX_NETWORK_NOTE,
        notice=notice,
    )


# Declared before /sandboxes/{profile_id}, which would otherwise take "new" for an id.
@router.get("/sandboxes/new", response_class=HTMLResponse)
async def new_sandbox(request: Request, now: NowDep) -> HTMLResponse:
    return await _sandbox_form(request, now, sandboxes.new_form())


@router.post("/sandboxes/new", response_class=HTMLResponse)
async def create_sandbox(request: Request, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    form = sandboxes.read_form("new", await _form(request))
    try:
        created = await api.create_sandbox_profile(form.name, form.spec(await api.images()))
    except (ApiError, new_run.FormError) as err:
        return await _sandbox_form(request, now, form, str(err))
    return _moved(request, f"/sandboxes/{created['id']}")


@router.get("/sandboxes/branches/{runner_id}/{key}/delete", response_class=HTMLResponse)
async def branch_delete_confirm(
    request: Request, runner_id: RunnerPath, key: BranchKey, now: NowDep
) -> HTMLResponse:
    return await _branch_dialog(request, runner_id, key, now)


async def _branch_dialog(
    request: Request, runner_id: str, key: str, now: int, notice: str = ""
) -> HTMLResponse:
    try:
        shelf = await _sandbox_shelf(request.app.state.api)
    except ApiError as err:
        return failed_overlay(request, PAGES["sandboxes"], err)
    found = sandboxes.find_branch(shelf.branches, runner_id, key)
    if found is None:
        return failed_overlay(
            request, PAGES["sandboxes"], ApiError("the runner holds no such branch", 404)
        )
    return _sandbox_render(
        request,
        shelf,
        now,
        "branch_delete_overlay.html",
        "branch_delete_page.html",
        branch=sandboxes.branch_rows([found], shelf.runners, now)[0],
        log_tail=found["log_tail"] or "",
        notice=notice,
    )


@router.post("/sandboxes/branches/{runner_id}/{key}/delete", response_class=HTMLResponse)
async def delete_branch(
    request: Request, runner_id: RunnerPath, key: BranchKey, now: NowDep
) -> Response:
    try:
        await request.app.state.api.delete_sandbox_branch(runner_id, key)
    except ApiError as err:
        if err.status == 404:
            return _moved(request, "/sandboxes")
        return await _branch_dialog(request, runner_id, key, now, str(err))
    return _moved(request, "/sandboxes")


@router.get("/sandboxes/{profile_id}", response_class=HTMLResponse)
async def sandbox(request: Request, profile_id: SandboxId, now: NowDep) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        found, shelf = await asyncio.gather(api.sandbox_profile(profile_id), _sandbox_shelf(api))
    except ApiError as err:
        return failed_overlay(request, PAGES["sandboxes"], err)
    return _sandbox_render(
        request,
        shelf,
        now,
        "sandbox_overlay.html",
        "sandbox_overlay_page.html",
        sandbox=sandboxes.sandbox_detail(
            found, shelf.branches, shelf.images, shelf.policies, shelf.runners, now
        ),
        copy_note=SANDBOX_COPY_NOTE,
        recipe_note=RECIPE_NOTE,
        named_note=NAMED_BY_NOTE,
        branches_note=BRANCHES_NOTE,
    )


@router.get("/sandboxes/{profile_id}/edit", response_class=HTMLResponse)
async def edit_sandbox(request: Request, profile_id: SandboxId, now: NowDep) -> HTMLResponse:
    try:
        found = await request.app.state.api.sandbox_profile(profile_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["sandboxes"], err)
    return await _sandbox_form(request, now, sandboxes.edit_form(found))


@router.post("/sandboxes/{profile_id}/edit", response_class=HTMLResponse)
async def update_sandbox(request: Request, profile_id: SandboxId, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    try:
        found = await api.sandbox_profile(profile_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["sandboxes"], err)
    form = sandboxes.read_form("edit", await _form(request), found)
    try:
        await api.update_sandbox_profile(profile_id, form.spec(await api.images()))
    except (ApiError, new_run.FormError) as err:
        return await _sandbox_form(request, now, form, str(err))
    return _moved(request, f"/sandboxes/{profile_id}")


async def _sandbox_delete(
    request: Request, profile_id: str, now: int, refusal: str = ""
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        found, shelf = await asyncio.gather(api.sandbox_profile(profile_id), _sandbox_shelf(api))
    except ApiError as err:
        return failed_overlay(request, PAGES["sandboxes"], err)
    if not refusal and found["policies"]:
        refusal = sandboxes.busy_note(found, shelf.policies)
    return _sandbox_render(
        request,
        shelf,
        now,
        "sandbox_delete_overlay.html",
        "sandbox_delete_page.html",
        sandbox=found,
        refusal=refusal,
    )


# A profile an a2a policy names is refused up front; the api decides again on the write.
@router.get("/sandboxes/{profile_id}/delete", response_class=HTMLResponse)
async def sandbox_delete_confirm(
    request: Request, profile_id: SandboxId, now: NowDep
) -> HTMLResponse:
    return await _sandbox_delete(request, profile_id, now)


@router.post("/sandboxes/{profile_id}/delete", response_class=HTMLResponse)
async def delete_sandbox(request: Request, profile_id: SandboxId, now: NowDep) -> Response:
    try:
        await request.app.state.api.delete_sandbox_profile(profile_id)
    except ApiError as err:
        if err.status != 409:
            return failed_overlay(request, PAGES["sandboxes"], err)
        return await _sandbox_delete(request, profile_id, now, str(err))
    return _moved(request, "/sandboxes")


KindFilter = Literal["all", "mount", "network", "shell", "mcp", "model", "a2a", "browser"]
KindQuery = Annotated[KindFilter, Query()]
PolicyTab = Literal["document", "used"]


def _policy_list(
    policies: list[Row], now: int, kind: KindFilter = "all", query: str = ""
) -> dict[str, object]:
    return {
        "policies": documents.policy_rows(policies, now),
        "policy_filters": POLICY_FILTERS,
        "policy_columns": POLICY_COLUMNS,
        "policy_note": POLICY_NOTE,
        "state": kind,
        "query": query,
    }


# Search and filters narrow the table through the api; the tiles always count every policy.
@router.get("/policies", response_class=HTMLResponse)
async def policy_shelf(
    request: Request, now: NowDep, kind: KindQuery = "all", q: SearchQuery = ""
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    fragment = wants_fragment(request)
    try:
        every = await api.policies()
        shown = (
            await api.policies(None if kind == "all" else kind, q or None)
            if kind != "all" or q
            else every
        )
        settings = None if fragment else await api.grant_settings()
    except ApiError as err:
        return failed(request, PAGES["policies"], err)
    return render(
        request,
        PAGES["policies"],
        documents.shelf(every),
        template="partials/policies_body.html" if fragment else "policies.html",
        grant_window=grant_views.window(settings, now) if settings else None,
        **_policy_list(shown, now, kind, q),
    )


# The strip redraws itself: with the api's refusal and what was typed, or with the new window.
@router.post("/grant-settings", response_class=HTMLResponse)
async def set_grant_window(request: Request, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    typed = (await _form(request)).get("window_minutes")
    try:
        settings, error = await api.set_grant_window(grant_views.minutes(typed)), ""
    except (ValueError, ApiError) as err:
        settings, error = None, grant_views.refused(err)
    if not error and not wants_fragment(request):
        return _moved(request, "/policies")
    try:
        settings = settings or await api.grant_settings()
    except ApiError as err:
        return failed(request, PAGES["policies"], err)
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        "partials/grant_window.html",
        {"grant_window": grant_views.window(settings, now, error, typed if error else None)},
    )


async def _policy_overlay(
    request: Request, now: int, overlay: str, page: str, **context: object
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        every = await api.policies()
    except ApiError as err:
        return failed_overlay(request, PAGES["policies"], err)
    return render(
        request,
        PAGES["policies"],
        documents.shelf(every),
        template=overlay if wants_fragment(request) else page,
        **_policy_list(every, now),
        **context,
    )


# What an mcp rule may name and a grant may pick: the catalog as it is now, secrets by name.
async def _mcp_choices(api: ApiClient, now: int) -> dict[str, object]:
    servers, secrets = await asyncio.gather(api.mcp_servers(), api.secrets())
    return {
        "servers": [row["name"] for row in servers if not row.get("disabled_at")],
        "secrets": {row["name"]: mcp_servers.secret_state(row, now) for row in secrets},
        "mounted": {
            row["name"]: f"{row['mount']} \u00b7 {mcp_servers.secret_state(row, now)}"
            for row in secrets
            if row.get("mount")
        },
    }


async def _policy_form(
    request: Request, now: int, form: documents.PolicyForm, notice: str = ""
) -> HTMLResponse:
    choices: dict[str, object] = {}
    try:
        if form.kind in ("mcp", "model"):
            choices = await _mcp_choices(request.app.state.api, now)
        elif form.kind == "a2a":
            found, registered, peers = await asyncio.gather(
                request.app.state.api.sandbox_profiles(),
                request.app.state.api.a2a_agents(),
                request.app.state.api.policies("a2a"),
            )
            choices = {
                "sandboxes": sandboxes.choices(found),
                "remote_agents": agents.choices(registered),
                "callers": documents.callers(peers),
            }
        elif form.kind == "browser":
            images, networks = await asyncio.gather(
                request.app.state.api.images(), request.app.state.api.policies("network")
            )
            choices = {
                "browser_images": documents.browser_images(form, images),
                "browser_networks": documents.browser_networks(form, networks),
            }
    except ApiError as err:
        return failed_overlay(request, PAGES["policies"], err)
    return await _policy_overlay(
        request,
        now,
        "policy_form_overlay.html",
        "policy_form_page.html",
        form=form,
        kinds=documents.KIND_LABELS,
        capabilities=documents.CAPABILITIES,
        skills=documents.SKILLS,
        protocols=documents.PROTOCOLS,
        modes=documents.MODES,
        dialects=documents.DIALECTS,
        effects=documents.EFFECTS,
        limits=documents.LIMITS,
        form_note=POLICY_FORM_NOTE,
        form_hint=POLICY_FORM_HINTS[form.kind],
        workspace_hint=WORKSPACE_HINT,
        access_hint=ACCESS_HINT,
        subscription_hint=SUBSCRIPTION_HINT,
        start_hint=START_HINT,
        notice=notice,
        **choices,
    )


# Declared before /policies/{policy_id}, which would otherwise take "new" for an id.
@router.get("/policies/new", response_class=HTMLResponse)
async def new_policy(request: Request, now: NowDep, kind: str = "mount") -> HTMLResponse:
    form = documents.new_form(kind)
    try:
        policies = await request.app.state.api.policies(kind=form.kind)
    except ApiError as err:
        return failed_overlay(request, PAGES["policies"], err)
    return await _policy_form(request, now, documents.default_name(form, policies))


# A step adds or drops a row and redraws the form; only a plain submit reaches the api.
@router.post("/policies/new", response_class=HTMLResponse)
async def create_policy(request: Request, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    fields = await _form(request)
    form = documents.read_form(fields)
    if fields.get("step"):
        try:
            stepped = form.stepped(fields["step"])
        except new_run.FormError as err:
            return await _policy_form(request, now, form, str(err))
        return await _policy_form(request, now, stepped)
    try:
        images = await api.images() if form.kind == "browser" else None
        document = form.document(images)
        if form.kind == "model":
            documents.check_credentials(document, {row["name"] for row in await api.secrets()})
        created, fresh = await api.create_policy(form.kind, document, form.checked_name())
    except (ApiError, new_run.FormError) as err:
        return await _policy_form(request, now, form, str(err))
    if fresh:
        return _moved(request, f"/policies/{created['id']}")
    return await _policy_overlay(
        request,
        now,
        "policy_exists_overlay.html",
        "policy_exists_page.html",
        existing=created,
        fields=form.fields(),
        exists_note=EXISTS_NOTE,
    )


async def _policy_panel(request: Request, policy_id: str, now: int, tab: PolicyTab) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    secrets: dict[str, Row | None] = {}
    networks: dict[str, Row] = {}
    callers: dict[str, str] = {}
    used = None
    try:
        found = await api.policy(policy_id)
        if tab == "used":
            named, runs = await asyncio.gather(
                api.profiles(policy=policy_id), api.runs(limit=100, policy=policy_id)
            )
            used = documents.used_by(found, named, runs, now)
        else:
            names = documents.secret_names(found)
            stored = await asyncio.gather(*(api.secret(name) for name in names))
            secrets = dict(zip(names, stored, strict=True))
            if found["kind"] == "browser" and (network := found["document"]["network"]["policy"]):
                networks = {network: await api.policy(network)}
            if found["kind"] == "a2a" and found["document"].get("serve"):
                callers = documents.callers(await api.policies("a2a"))
    except ApiError as err:
        return failed_overlay(request, PAGES["policies"], err)
    return await _policy_overlay(
        request,
        now,
        "policy_overlay.html",
        "policy_overlay_page.html",
        policy=documents.policy_detail(found, secrets, now, networks, callers),
        used=used,
        tab=tab,
        identity_note=IDENTITY_NOTE,
        secrets_note=SECRETS_NOTE,
        budget_note=BUDGET_NOTE,
        start_note=START_NOTE,
        used_note=USED_NOTE,
    )


@router.get("/policies/{policy_id}", response_class=HTMLResponse)
async def policy(request: Request, policy_id: str, now: NowDep) -> HTMLResponse:
    return await _policy_panel(request, policy_id, now, "document")


@router.get("/policies/{policy_id}/used", response_class=HTMLResponse)
async def policy_used(request: Request, policy_id: str, now: NowDep) -> HTMLResponse:
    return await _policy_panel(request, policy_id, now, "used")


@router.get("/policies/{policy_id}/new", response_class=HTMLResponse)
async def policy_from(request: Request, policy_id: str, now: NowDep) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        found = await api.policy(policy_id)
        policies = await api.policies(kind=found["kind"])
    except ApiError as err:
        return failed_overlay(request, PAGES["policies"], err)
    form = documents.default_name(documents.from_document(found), policies)
    return await _policy_form(request, now, form)


async def _policy_delete_dialog(
    request: Request, now: int, found: Row, refusal: str
) -> HTMLResponse:
    return await _policy_overlay(
        request,
        now,
        "policy_delete_overlay.html",
        "policy_delete_page.html",
        policy=found,
        refusal=refusal,
    )


# A policy something names is refused up front; the api decides again on the write.
@router.get("/policies/{policy_id}/delete", response_class=HTMLResponse)
async def policy_delete_confirm(request: Request, policy_id: str, now: NowDep) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        found = await api.policy(policy_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["policies"], err)
    return await _policy_delete_dialog(request, now, found, documents.busy_note(found))


@router.post("/policies/{policy_id}/delete", response_class=HTMLResponse)
async def delete_policy(request: Request, policy_id: str, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    try:
        found = await api.policy(policy_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["policies"], err)
    try:
        await api.delete_policy(policy_id)
    except ApiError as err:
        if err.status != 409:
            return failed_overlay(request, PAGES["policies"], err)
        return await _policy_delete_dialog(request, now, found, str(err))
    return _moved(request, "/policies")


SecretName = Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]
SecretTab = Literal["overview", "used", "events"]
VaultQuery = Annotated[vault.State, Query()]
# A secret may be named "new", so the dialog lives at a path no name can take.
VAULT_NEW = "/secrets/_new"


def _secret_list(
    secrets: list[Row], now: int, state: vault.State = "all", query: str = ""
) -> dict[str, object]:
    return {
        "secrets": vault.secret_rows(secrets, now),
        "secret_filters": SECRET_FILTERS,
        "secret_columns": SECRET_COLUMNS,
        "secret_note": TYPED_ONCE_NOTE,
        "state": state,
        "query": query,
    }


# Search and filters narrow the table through the api; the tiles always count every secret.
@router.get("/secrets", response_class=HTMLResponse)
async def secret_shelf(
    request: Request, now: NowDep, state: VaultQuery = "all", q: SearchQuery = ""
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        every = await api.secrets()
        shown = (
            await api.secrets(*vault.api_filter(state), q or None) if state != "all" or q else every
        )
    except ApiError as err:
        return failed(request, PAGES["secrets"], err)
    return render(
        request,
        PAGES["secrets"],
        vault.shelf(every),
        template="partials/secrets_body.html" if wants_fragment(request) else "secrets.html",
        **_secret_list(shown, now, state, q),
    )


def _secret_overlay(
    request: Request, every: list[Row], now: int, partial: str, **context: object
) -> HTMLResponse:
    return render(
        request,
        PAGES["secrets"],
        vault.shelf(every),
        template="secret_overlay.html" if wants_fragment(request) else "secret_overlay_page.html",
        **_secret_list(every, now),
        partial=f"partials/{partial}",
        never_note=NEVER_NOTE,
        **context,
    )


Refused = ApiError | new_run.FormError


# Only the name, the term and the mount go back into a form; nothing here reads the value.
def _term_context(fields: dict[str, str], now: int) -> dict[str, object]:
    return {
        "terms": vault.terms(now, vault.shown_term(fields)),
        "confirmed": vault.confirmed(fields),
    }


async def _new_secret(
    request: Request, now: int, fields: dict[str, str], err: Refused | None = None
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        every = await api.secrets()
    except ApiError as failure:
        return failed_overlay(request, PAGES["secrets"], failure)
    return _secret_overlay(
        request,
        every,
        now,
        "secret_form.html",
        name=fields.get("name", "").strip(),
        **_term_context(fields, now),
        mount=vault.new_mount(fields, _mount_refusal(err)),
        form_note=SENT_ONCE_NOTE,
        notice=_notice(err),
    )


def _refusal(err: Refused) -> str:
    unprocessable = isinstance(err, ApiError) and err.status == HTTPStatus.UNPROCESSABLE_ENTITY
    return vault.REFUSED_NOTE if unprocessable else str(err)


def _mount_refusal(err: Refused | None) -> str:
    return err.fields.get("mount", "") if isinstance(err, ApiError) else ""


# A refused path is explained under its field; the notice is for anything else that was refused.
def _notice(err: Refused | None) -> str:
    if err is None:
        return ""
    if isinstance(err, ApiError) and set(err.fields) == {"mount"}:
        return ""
    return _refusal(err)


@router.get(VAULT_NEW, response_class=HTMLResponse)
async def new_secret(request: Request, now: NowDep, mount: str = "") -> HTMLResponse:
    return await _new_secret(request, now, {"mount": "yes"} if mount == "yes" else {})


# The value is read from the body, posted once and dropped: a refused form comes back without it.
@router.post(VAULT_NEW, response_class=HTMLResponse)
async def create_secret(request: Request, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    fields = await _form(request)
    name = fields.get("name", "").strip()
    try:
        created = await api.create_secret(
            name,
            vault.value_of(fields),
            vault.expires_at(fields, now),
            vault.mount_of(fields, name),
        )
    except (ApiError, new_run.FormError) as err:
        return await _new_secret(request, now, fields, err)
    return _moved(request, f"/secrets/{created['name']}")


async def _secret_panel(
    request: Request,
    name: str,
    now: int,
    tab: SecretTab,
    scope: events.SecretScope = "all",
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        detail = await api.secret_detail(name)
    except ApiError as err:
        return failed_overlay(request, PAGES["secrets"], err)
    seqs = {found["run_id"]: found["seq"] for found in detail.secret["runs"]}
    return _secret_overlay(
        request,
        detail.secrets,
        now,
        "secret_panel.html",
        secret=vault.secret_detail(
            detail.secret, detail.events, detail.policies, detail.profiles, now
        ),
        tab=tab,
        write_only_note=WRITE_ONLY_NOTE,
        named_note=NAMED_NOTE,
        held_note=HELD_NOTE,
        issued_note=ISSUED_NOTE,
        scopes=events.SECRET_SCOPES,
        scope=scope,
        audit_rows=events.secret_audit(detail.events, seqs, scope, name, now),
    )


@router.get("/secrets/{name}", response_class=HTMLResponse)
async def secret(request: Request, name: SecretName, now: NowDep) -> HTMLResponse:
    return await _secret_panel(request, name, now, "overview")


@router.get("/secrets/{name}/used", response_class=HTMLResponse)
async def secret_used(request: Request, name: SecretName, now: NowDep) -> HTMLResponse:
    return await _secret_panel(request, name, now, "used")


@router.get("/secrets/{name}/events", response_class=HTMLResponse)
async def secret_events(
    request: Request, name: SecretName, now: NowDep, scope: events.SecretScope = "all"
) -> HTMLResponse:
    return await _secret_panel(request, name, now, "events", scope)


@router.get("/secrets/{name}/events/export")
async def secret_events_export(request: Request, name: SecretName) -> Response:
    api: ApiClient = request.app.state.api
    try:
        rows = await api.secret_events(name, limit=1000)
    except ApiError as err:
        return failed(request, PAGES["secrets"], err)
    return Response(
        json.dumps(rows, indent=2),
        media_type="application/json",
        headers=attachment(f"{name}-events.json"),
    )


async def _secret_dialog(
    request: Request, name: str, now: int, partial: str, **context: object
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        detail = await api.secret_detail(name)
    except ApiError as err:
        return failed_overlay(request, PAGES["secrets"], err)
    return _secret_overlay(
        request,
        detail.secrets,
        now,
        partial,
        secret=vault.secret_detail(
            detail.secret, detail.events, detail.policies, detail.profiles, now
        ),
        **context,
    )


@router.get("/secrets/{name}/rotate", response_class=HTMLResponse)
async def rotate_dialog(request: Request, name: SecretName, now: NowDep) -> HTMLResponse:
    return await _secret_dialog(
        request, name, now, "secret_rotate.html", form_note=ROTATE_NOTE, notice=""
    )


@router.post("/secrets/{name}/rotate", response_class=HTMLResponse)
async def rotate_secret(request: Request, name: SecretName, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    try:
        await api.rotate_secret(name, vault.value_of(await _form(request)))
    except (ApiError, new_run.FormError) as err:
        return await _secret_dialog(
            request, name, now, "secret_rotate.html", form_note=ROTATE_NOTE, notice=_refusal(err)
        )
    return _moved(request, f"/secrets/{name}")


def _expiry_context(fields: dict[str, str], now: int, notice: str = "") -> dict[str, object]:
    return _term_context(fields, now) | {"form_note": EXPIRY_NOTE, "notice": notice}


@router.get("/secrets/{name}/expiry", response_class=HTMLResponse)
async def expiry_dialog(request: Request, name: SecretName, now: NowDep) -> HTMLResponse:
    context = _expiry_context({}, now)
    return await _secret_dialog(request, name, now, "secret_expiry.html", **context)


@router.post("/secrets/{name}/expiry", response_class=HTMLResponse)
async def set_secret_expiry(request: Request, name: SecretName, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    fields = await _form(request)
    try:
        await api.set_secret_expiry(name, vault.expires_at(fields, now))
    except (ApiError, new_run.FormError) as err:
        context = _expiry_context(fields, now, _refusal(err))
        return await _secret_dialog(request, name, now, "secret_expiry.html", **context)
    return _moved(request, f"/secrets/{name}")


async def _mount_dialog(
    request: Request,
    name: str,
    now: int,
    fields: dict[str, str],
    err: Refused | None = None,
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        found = await api.secret(name)
    except ApiError as failure:
        return failed_overlay(request, PAGES["secrets"], failure)
    current = found["mount"] if found else None
    return await _secret_dialog(
        request,
        name,
        now,
        "secret_mount.html",
        mount=vault.kept_mount(fields, current, _mount_refusal(err)),
        form_note=MOUNT_NOTE,
        notice=_notice(err),
    )


@router.get("/secrets/{name}/mount", response_class=HTMLResponse)
async def mount_dialog(request: Request, name: SecretName, now: NowDep) -> HTMLResponse:
    return await _mount_dialog(request, name, now, {})


@router.post("/secrets/{name}/mount", response_class=HTMLResponse)
async def set_secret_mount(request: Request, name: SecretName, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    fields = await _form(request)
    try:
        await api.set_secret_mount(name, vault.mount_of(fields, name))
    except (ApiError, new_run.FormError) as err:
        return await _mount_dialog(request, name, now, fields, err)
    return _moved(request, f"/secrets/{name}")


@router.get("/secrets/{name}/delete", response_class=HTMLResponse)
async def delete_secret_confirm(request: Request, name: SecretName, now: NowDep) -> HTMLResponse:
    return await _secret_dialog(
        request, name, now, "secret_delete.html", delete_note=ERASED_NOTE, refusal=""
    )


# The api decides and audits the refusal; the confirm only asks, it never answers for it.
@router.post("/secrets/{name}/delete", response_class=HTMLResponse)
async def delete_secret(request: Request, name: SecretName, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    try:
        await api.delete_secret(name)
    except ApiError as err:
        if err.status != HTTPStatus.CONFLICT:
            return failed_overlay(request, PAGES["secrets"], err)
        return await _secret_dialog(
            request, name, now, "secret_delete.html", delete_note="", refusal=str(err)
        )
    return _moved(request, "/secrets")


ServerName = Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")]
ServerQuery = Annotated[mcp_servers.State, Query()]
ServerAct = Literal["disable", "enable"]
# A server may be named "new", so the dialog lives at a path no name can take.
SERVER_NEW = "/mcp/_new"


@dataclass(frozen=True)
class Registry:
    servers: list[Row]
    policies: dict[str, Row]
    secrets: dict[str, Row]


async def _registry(api: ApiClient) -> Registry:
    servers, policies, secrets = await asyncio.gather(
        api.mcp_servers(), api.policies("mcp"), api.secrets()
    )
    return Registry(
        servers,
        {policy["id"]: policy for policy in policies},
        {secret["name"]: secret for secret in secrets},
    )


def _server_list(
    registry: Registry, now: int, state: mcp_servers.State = "all", query: str = ""
) -> dict[str, object]:
    names = {key: policy.get("name") or "" for key, policy in registry.policies.items()}
    shown = mcp_servers.pick(registry.servers, state, query, names)
    return {
        "servers": mcp_servers.server_rows(shown, registry.policies, registry.secrets, now),
        "server_filters": SERVER_FILTERS,
        "server_columns": SERVER_COLUMNS,
        "server_note": SERVERS_NOTE,
        "state": state,
        "query": query,
    }


# Search and filters narrow the table here; the api answers every server in one list.
@router.get("/mcp", response_class=HTMLResponse)
async def server_shelf(
    request: Request, now: NowDep, state: ServerQuery = "all", q: SearchQuery = ""
) -> HTMLResponse:
    try:
        registry = await _registry(request.app.state.api)
    except ApiError as err:
        return failed(request, PAGES["mcp"], err)
    return render(
        request,
        PAGES["mcp"],
        mcp_servers.shelf(registry.servers),
        template="partials/mcp_body.html" if wants_fragment(request) else "mcp.html",
        **_server_list(registry, now, state, q),
    )


def _server_overlay(
    request: Request, registry: Registry, now: int, partial: str, **context: object
) -> HTMLResponse:
    return render(
        request,
        PAGES["mcp"],
        mcp_servers.shelf(registry.servers),
        template="mcp_overlay.html" if wants_fragment(request) else "mcp_overlay_page.html",
        **_server_list(registry, now),
        partial=f"partials/{partial}",
        **context,
    )


async def _server_form(
    request: Request,
    now: int,
    form: mcp_servers.ServerForm,
    editing: bool,
    notice: str = "",
) -> HTMLResponse:
    try:
        registry = await _registry(request.app.state.api)
    except ApiError as err:
        return failed_overlay(request, PAGES["mcp"], err)
    secrets = list(registry.secrets.values())
    return _server_overlay(
        request,
        registry,
        now,
        "mcp_form.html",
        form=form,
        editing=editing,
        credentials=mcp_servers.credentials(secrets, form.credential, now),
        form_note=EDIT_NOTE if editing else REGISTER_NOTE,
        credential_note=CREDENTIAL_NOTE,
        plain_warning=mcp_servers.plain_note(form.url),
        notice=notice,
    )


@router.post("/mcp/_plain", response_class=HTMLResponse)
async def plain_warning(request: Request) -> HTMLResponse:
    fields = await _form(request)
    url = fields.get("url") or fields.get("card_url", "")
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(
        request, "partials/mcp_plain.html", {"plain_warning": mcp_servers.plain_note(url)}
    )


@router.get(SERVER_NEW, response_class=HTMLResponse)
async def new_server(request: Request, now: NowDep) -> HTMLResponse:
    return await _server_form(request, now, mcp_servers.ServerForm(), editing=False)


@router.post(SERVER_NEW, response_class=HTMLResponse)
async def register_server(request: Request, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    form = mcp_servers.read_form(await _form(request))
    try:
        created = await api.register_server(form.body())
    except (ApiError, new_run.FormError) as err:
        return await _server_form(request, now, form, editing=False, notice=str(err))
    return _moved(request, f"/mcp/{created['name']}")


async def _changed(api: ApiClient, name: str) -> Row | None:
    params = {"event": "mcp_server_updated", "limit": 100, "order": "desc"}
    rows = await api.trail(params)
    return next((row for row in rows if row["data"].get("name") == name), None)


@router.get("/mcp/{name}", response_class=HTMLResponse)
async def server(request: Request, name: ServerName, now: NowDep) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        registry, found, changed = await asyncio.gather(
            _registry(api), api.mcp_server(name), _changed(api, name)
        )
    except ApiError as err:
        return failed_overlay(request, PAGES["mcp"], err)
    return _server_overlay(
        request,
        registry,
        now,
        "mcp_panel.html",
        server=mcp_servers.server_detail(found, registry.policies, registry.secrets, changed, now),
        entry_note=ENTRY_NOTE,
        naming_note=NAMING_NOTE.format(name=name),
        holding_note=HOLDING_NOTE.format(name=name),
        calls_note=CALLS_NOTE,
    )


# The tools a server lists, for the tool suggestions of the mcp policy form.
@router.get("/mcp/{name}/tools")
async def server_tools(request: Request, name: ServerName, now: NowDep) -> JSONResponse:
    api: ApiClient = request.app.state.api
    try:
        listed = await api.server_tools(name)
    except ApiError as err:
        return JSONResponse({"tools": [], "note": str(err)}, status_code=err.status or 502)
    return JSONResponse({"tools": listed["tools"], "note": mcp_servers.tools_note(listed, now)})


async def _external_server(api: ApiClient, name: str) -> Row:
    found = await api.mcp_server(name)
    if not mcp_servers.external(found):
        raise ApiError(f"mcp server {name} is built-in and cannot change", HTTPStatus.CONFLICT)
    return found


@router.get("/mcp/{name}/edit", response_class=HTMLResponse)
async def edit_server(request: Request, name: ServerName, now: NowDep) -> HTMLResponse:
    try:
        found = await _external_server(request.app.state.api, name)
    except ApiError as err:
        return failed_overlay(request, PAGES["mcp"], err)
    return await _server_form(request, now, mcp_servers.from_server(found), editing=True)


@router.post("/mcp/{name}/edit", response_class=HTMLResponse)
async def update_server(request: Request, name: ServerName, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    form = replace(mcp_servers.read_form(await _form(request)), name=name)
    try:
        changed = form.patch(await _external_server(api, name))
        if changed:
            await api.patch_server(name, changed)
    except (ApiError, new_run.FormError) as err:
        return await _server_form(request, now, form, editing=True, notice=str(err))
    return _moved(request, f"/mcp/{name}")


@router.get("/mcp/{name}/disable", response_class=HTMLResponse)
async def disable_confirm(request: Request, name: ServerName, now: NowDep) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        registry, found = await asyncio.gather(_registry(api), _external_server(api, name))
    except ApiError as err:
        return failed_overlay(request, PAGES["mcp"], err)
    return _server_overlay(
        request,
        registry,
        now,
        "mcp_disable.html",
        name=name,
        change=mcp_servers.disable(found, registry.policies),
        disable_note=DISABLE_NOTE.format(name=name),
    )


# The api decides and audits; Enable asks nothing, it only brings the server back for new Runs.
@router.post("/mcp/{name}/{act}", response_class=HTMLResponse)
async def switch_server(request: Request, name: ServerName, act: ServerAct) -> Response:
    try:
        await request.app.state.api.switch_server(name, act)
    except ApiError as err:
        return failed_overlay(request, PAGES["mcp"], err)
    return _moved(request, f"/mcp/{name}")


AgentName = Annotated[str, Path(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
AgentQuery = Annotated[agents.State, Query()]
AgentAct = Literal["disable", "enable"]
# No agent name starts with an underscore, so the dialog cannot shadow one.
AGENT_NEW = "/a2a/_new"


@dataclass(frozen=True)
class Agents:
    agents: list[Row]
    cards: dict[str, Row]
    policies: dict[str, Row]
    secrets: dict[str, Row]


# The list names no read card, so each agent's kept card tells a changed one apart.
async def _agents(api: ApiClient) -> Agents:
    found, policies, secrets = await asyncio.gather(
        api.a2a_agents(), api.policies("a2a"), api.secrets()
    )
    pinned = [agent["name"] for agent in found if agent.get("card_digest")]
    cards = await asyncio.gather(*(api.agent_card(name) for name in pinned))
    return Agents(
        found,
        dict(zip(pinned, cards, strict=True)),
        {policy["id"]: policy for policy in policies},
        {secret["name"]: secret for secret in secrets},
    )


def _agent_list(
    held: Agents, now: int, state: agents.State = "all", query: str = ""
) -> dict[str, object]:
    names = {key: policy.get("name") or "" for key, policy in held.policies.items()}
    shown = agents.pick(held.agents, state, query, names)
    return {
        "agents": agents.agent_rows(shown, held.cards, held.policies, held.secrets, now),
        "agent_filters": AGENT_FILTERS,
        "agent_columns": AGENT_COLUMNS,
        "agent_note": AGENTS_NOTE,
        "state": state,
        "query": query,
    }


@router.get("/a2a", response_class=HTMLResponse)
async def agent_shelf(
    request: Request, now: NowDep, state: AgentQuery = "all", q: SearchQuery = ""
) -> HTMLResponse:
    try:
        held = await _agents(request.app.state.api)
    except ApiError as err:
        return failed(request, PAGES["a2a"], err)
    return render(
        request,
        PAGES["a2a"],
        agents.shelf(held.agents),
        template="partials/a2a_body.html" if wants_fragment(request) else "a2a.html",
        **_agent_list(held, now, state, q),
    )


def _agent_overlay(
    request: Request, held: Agents, now: int, partial: str, **context: object
) -> HTMLResponse:
    return render(
        request,
        PAGES["a2a"],
        agents.shelf(held.agents),
        template="a2a_overlay.html" if wants_fragment(request) else "a2a_overlay_page.html",
        **_agent_list(held, now),
        partial=f"partials/{partial}",
        **context,
    )


async def _agent_form(
    request: Request, now: int, form: agents.AgentForm, editing: bool, notice: str = ""
) -> HTMLResponse:
    try:
        held = await _agents(request.app.state.api)
    except ApiError as err:
        return failed_overlay(request, PAGES["a2a"], err)
    secrets = list(held.secrets.values())
    return _agent_overlay(
        request,
        held,
        now,
        "a2a_form.html",
        form=form,
        editing=editing,
        credentials=mcp_servers.credentials(secrets, form.credential, now),
        form_note=AGENT_EDIT_NOTE if editing else AGENT_REGISTER_NOTE,
        credential_note=AGENT_CREDENTIAL_NOTE,
        notice=notice,
    )


@router.get(AGENT_NEW, response_class=HTMLResponse)
async def new_agent(request: Request, now: NowDep) -> HTMLResponse:
    return await _agent_form(request, now, agents.AgentForm(), editing=False)


@router.post(AGENT_NEW, response_class=HTMLResponse)
async def register_agent(request: Request, now: NowDep) -> Response:
    form = agents.read_form(await _form(request))
    try:
        created = await request.app.state.api.register_agent(form.body())
    except (ApiError, new_run.FormError) as err:
        return await _agent_form(request, now, form, editing=False, notice=str(err))
    return _moved(request, f"/a2a/{created['name']}")


async def _agent_changed(api: ApiClient, name: str) -> Row | None:
    params = {"event": "a2a_agent_updated", "limit": 100, "order": "desc"}
    rows = await api.trail(params)
    return next((row for row in rows if row["data"].get("name") == name), None)


async def _agent_panel(
    request: Request, name: str, now: int, card: Row | None = None, notice: str = ""
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        held, found, change, kept = await asyncio.gather(
            _agents(api), api.a2a_agent(name), _agent_changed(api, name), api.agent_card(name)
        )
    except ApiError as err:
        return failed_overlay(request, PAGES["a2a"], err)
    return _agent_overlay(
        request,
        held,
        now,
        "a2a_panel.html",
        agent=agents.agent_detail(found, card or kept, held.policies, held.secrets, change, now),
        entry_note=AGENT_ENTRY_NOTE,
        naming_note=AGENT_NAMING_NOTE.format(name=name),
        holding_note=AGENT_HOLDING_NOTE.format(name=name),
        card_note=CARD_NOTE,
        notice=notice,
    )


@router.get("/a2a/{name}", response_class=HTMLResponse)
async def agent(request: Request, name: AgentName, now: NowDep) -> HTMLResponse:
    return await _agent_panel(request, name, now)


# The answer carries why no runner read it, which the kept card cannot.
@router.post("/a2a/{name}/card", response_class=HTMLResponse)
async def read_card(request: Request, name: AgentName, now: NowDep) -> HTMLResponse:
    try:
        card = await request.app.state.api.read_card(name)
    except ApiError as err:
        return await _agent_panel(request, name, now, notice=str(err))
    return await _agent_panel(request, name, now, card)


@router.post("/a2a/{name}/pin", response_class=HTMLResponse)
async def pin_card(request: Request, name: AgentName, now: NowDep) -> Response:
    digest = (await _form(request)).get("digest", "")
    try:
        await request.app.state.api.pin_card(name, digest)
    except ApiError as err:
        return await _agent_panel(request, name, now, notice=str(err))
    return _moved(request, f"/a2a/{name}")


@router.get("/a2a/{name}/edit", response_class=HTMLResponse)
async def edit_agent(request: Request, name: AgentName, now: NowDep) -> HTMLResponse:
    try:
        found = await request.app.state.api.a2a_agent(name)
    except ApiError as err:
        return failed_overlay(request, PAGES["a2a"], err)
    return await _agent_form(request, now, agents.from_agent(found), editing=True)


@router.post("/a2a/{name}/edit", response_class=HTMLResponse)
async def update_agent(request: Request, name: AgentName, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    form = replace(agents.read_form(await _form(request)), name=name)
    try:
        changed = form.patch(await api.a2a_agent(name))
        if changed:
            await api.patch_agent(name, changed)
    except (ApiError, new_run.FormError) as err:
        return await _agent_form(request, now, form, editing=True, notice=str(err))
    return _moved(request, f"/a2a/{name}")


@router.get("/a2a/{name}/disable", response_class=HTMLResponse)
async def disable_agent_confirm(request: Request, name: AgentName, now: NowDep) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        held, found = await asyncio.gather(_agents(api), api.a2a_agent(name))
    except ApiError as err:
        return failed_overlay(request, PAGES["a2a"], err)
    return _agent_overlay(
        request,
        held,
        now,
        "a2a_disable.html",
        name=name,
        change=agents.disable(found, held.policies),
        disable_note=AGENT_DISABLE_NOTE.format(name=name),
    )


@router.post("/a2a/{name}/{act}", response_class=HTMLResponse)
async def switch_agent(request: Request, name: AgentName, act: AgentAct) -> Response:
    try:
        await request.app.state.api.switch_agent(name, act)
    except ApiError as err:
        return failed_overlay(request, PAGES["a2a"], err)
    return _moved(request, f"/a2a/{name}")


AuditQuery = Annotated[trail.Category, Query()]
AfterQuery = Annotated[int, Query(ge=0)]
AuditTab = Literal["overview", "logs"]


async def _trail(api: ApiClient, state: trail.Category, query: str, limit: int) -> list[Row]:
    found = trail.params(state, query)
    if found is None:
        return []
    return await api.trail({**found, "limit": limit, "order": "desc"})


async def _held(api: ApiClient, row: Row) -> Row | None:
    run_id = row.get("run_id")
    if not run_id:
        return None
    try:
        return await api.run(run_id)
    except ApiError as err:
        if err.status == 404:
            return None
        raise


# A run's own timeline when the event has one, else the latest events of its runner.
async def _timeline(api: ApiClient, row: Row, run: Row | None) -> list[Row]:
    if run is not None:
        return await api.run_events(run["id"])
    if row.get("runner_id"):
        return await api.events(row["runner_id"])
    return []


# The whole trail answers the tiles; the filter and the search narrow only the table.
async def _audit_page(
    request: Request,
    now: int,
    state: trail.Category,
    query: str,
    template: str = "audit.html",
    **popup: object,
) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        rows, summary, runners, runs = await asyncio.gather(
            _trail(api, state, query, trail.PAGE_SIZE),
            api.trail_summary(),
            api.runners(),
            api.runs(limit=100),
        )
    except ApiError as err:
        return failed(request, PAGES["audit"], err)
    names = {runner["id"]: runner["name"] for runner in runners}
    seqs = {found["id"]: found["seq"] for found in runs}
    return render(
        request,
        PAGES["audit"],
        trail.tiles(summary),
        template="partials/audit_body.html" if wants_fragment(request) else template,
        audit_rows=trail.audit_rows(rows, seqs, names, now),
        audit_filters=trail.AUDIT_FILTERS,
        audit_columns=trail.AUDIT_COLUMNS,
        audit_note=trail.AUDIT_NOTE,
        after=max((row["seq"] for row in rows), default=summary["last_seq"] or 0),
        state=state,
        query=query,
        **popup,
    )


@router.get("/audit", response_class=HTMLResponse)
async def audit(
    request: Request, now: NowDep, state: AuditQuery = "all", q: SearchQuery = ""
) -> HTMLResponse:
    return await _audit_page(request, now, state, q)


# Newer rows go on top of the table; the page keeps the last seq it has shown.
@router.get("/audit/tail", response_class=HTMLResponse)
async def audit_tail(
    request: Request, now: NowDep, after: AfterQuery, state: AuditQuery = "all", q: SearchQuery = ""
) -> Response:
    api: ApiClient = request.app.state.api
    found = trail.params(state, q)
    if found is None:
        return Response(status_code=204)
    try:
        rows, runners, runs = await asyncio.gather(
            api.trail({**found, "after": after, "limit": trail.PAGE_SIZE}),
            api.runners(),
            api.runs(limit=100),
        )
    except ApiError:
        return Response(status_code=204)
    if not rows:
        return Response(status_code=204)
    seqs = {run["id"]: run["seq"] for run in runs}
    names = {runner["id"]: runner["name"] for runner in runners}
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        "partials/audit_tail.html",
        {"audit_rows": trail.audit_rows(rows[::-1], seqs, names, now), "after": rows[-1]["seq"]},
    )


@router.get("/audit/export")
async def audit_export(
    request: Request, state: AuditQuery = "all", q: SearchQuery = ""
) -> Response:
    api: ApiClient = request.app.state.api
    try:
        rows = await _trail(api, state, q, trail.EXPORT_SIZE)
    except ApiError as err:
        return failed(request, PAGES["audit"], err)
    return Response(
        json.dumps(rows, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="audit.json"'},
    )


# The popup an event row opens. A plain request gets it over the trail, so a link
# to one event can be shared.
async def _audit_popup(request: Request, event_id: str, now: int, tab: AuditTab) -> HTMLResponse:
    api: ApiClient = request.app.state.api
    try:
        picked, runners, policies = await asyncio.gather(
            api.trail_event(event_id), api.runners(), api.policies()
        )
        run = await _held(api, picked)
        lines = await _timeline(api, picked, run) if tab == "logs" else []
    except ApiError as err:
        return failed_overlay(request, PAGES["audit"], err)
    names = {runner["id"]: runner["name"] for runner in runners}
    named = {policy["id"]: policy.get("name") or "" for policy in policies}
    popup = {
        "detail": trail.detail(picked, run, names, named),
        "tab": tab,
        "log_lines": trail.timeline(lines, names, event_id),
        "denial_note": trail.DENIAL_NOTE,
    }
    if wants_fragment(request):
        return render(request, PAGES["audit"], None, template="audit_overlay.html", **popup)
    return await _audit_page(request, now, "all", "", "audit_overlay_page.html", **popup)


# Declared after /audit/tail and /audit/export, which this path would otherwise take for an id.
@router.get("/audit/{event_id}", response_class=HTMLResponse)
async def audit_event(request: Request, event_id: str, now: NowDep) -> HTMLResponse:
    return await _audit_popup(request, event_id, now, "overview")


@router.get("/audit/{event_id}/logs", response_class=HTMLResponse)
async def audit_event_logs(request: Request, event_id: str, now: NowDep) -> HTMLResponse:
    return await _audit_popup(request, event_id, now, "logs")
