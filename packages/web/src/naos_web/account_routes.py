import asyncio
from http import HTTPStatus
from typing import Annotated, Literal

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import HTMLResponse, Response

from naos_web import accounts
from naos_web.client import ApiClient, ApiError, Row
from naos_web.clock import NowDep
from naos_web.pages import PAGES
from naos_web.routes import (
    MAX_FORM_BYTES,
    SearchQuery,
    _body,
    _form,
    _moved,
    failed,
    failed_overlay,
    render,
    wants_fragment,
)
from naos_web.sessions import current

router = APIRouter()

UserId = Annotated[str, Path(pattern=r"^usr_[0-9a-f]{32}$")]
GroupId = Annotated[str, Path(pattern=r"^grp_[0-9a-f]{32}$")]
UserStateQuery = Annotated[accounts.UserState, Query()]
GroupStateQuery = Annotated[accounts.GroupState, Query()]
Confirm = Literal["disable", "delete"]


def _me() -> str:
    session = current.get()
    return session.user_id if session else ""


async def _both(api: ApiClient) -> tuple[list[Row], list[Row]]:
    users, groups = await asyncio.gather(api.users(), api.groups())
    return users, groups


def _user_list(
    users: list[Row],
    groups: list[Row],
    now: int,
    state: accounts.UserState = "all",
    query: str = "",
) -> dict[str, object]:
    shown = accounts.shown_users(users, groups, state, query)
    return {
        "users": accounts.user_rows(shown, groups, _me(), now),
        "user_filters": accounts.USER_FILTERS,
        "user_columns": accounts.USER_COLUMNS,
        "users_note": accounts.USERS_NOTE,
        "state": state,
        "query": query,
    }


@router.get("/users", response_class=HTMLResponse)
async def user_shelf(
    request: Request, now: NowDep, state: UserStateQuery = "all", q: SearchQuery = ""
) -> HTMLResponse:
    try:
        users, groups = await _both(request.app.state.api)
    except ApiError as err:
        return failed(request, PAGES["users"], err)
    return render(
        request,
        PAGES["users"],
        accounts.users_shelf(users, groups),
        template="partials/users_body.html" if wants_fragment(request) else "users.html",
        **_user_list(users, groups, now, state, q),
    )


async def _user_overlay(request: Request, now: int, partial: str, **context: object) -> Response:
    try:
        users, groups = await _both(request.app.state.api)
    except ApiError as err:
        return failed_overlay(request, PAGES["users"], err)
    return render(
        request,
        PAGES["users"],
        accounts.users_shelf(users, groups),
        template="account_overlay.html" if wants_fragment(request) else "users_overlay_page.html",
        **_user_list(users, groups, now),
        partial=f"partials/{partial}",
        name_hint=accounts.NAME_HINT,
        password_hint=accounts.PASSWORD_HINT,
        **context,
    )


def _said(err: ApiError) -> str:
    if err.status == HTTPStatus.UNPROCESSABLE_ENTITY and err.fields:
        return "; ".join(f"{field}: {why}" for field, why in err.fields.items())
    return str(err)


@router.get("/users/_new", response_class=HTMLResponse)
async def new_user(request: Request, now: NowDep) -> Response:
    return await _user_overlay(request, now, "user_form.html", mode="new", name="", notice="")


@router.post("/users/_new", response_class=HTMLResponse)
async def create_user(request: Request, now: NowDep) -> Response:
    fields = await _form(request)
    name = fields.get("name", "").strip()
    api: ApiClient = request.app.state.api
    try:
        await api.create_user(name, fields.get("password", ""))
    except ApiError as err:
        return await _user_overlay(
            request, now, "user_form.html", mode="new", name=name, notice=_said(err)
        )
    return _moved(request, "/users")


async def _one_user(request: Request, user_id: str) -> Row | Response:
    api: ApiClient = request.app.state.api
    try:
        return await api.user(user_id)
    except ApiError as err:
        return failed_overlay(request, PAGES["users"], err)


async def _user_form(
    request: Request, now: int, user_id: str, mode: str, name: str | None, notice: str = ""
) -> Response:
    user = await _one_user(request, user_id)
    if isinstance(user, Response):
        return user
    return await _user_overlay(
        request,
        now,
        "user_form.html",
        mode=mode,
        user=user,
        subject=accounts.user_subject(user),
        name=user["name"] if name is None else name,
        notice=notice,
    )


@router.get("/users/{user_id}/rename", response_class=HTMLResponse)
async def rename_dialog(request: Request, user_id: UserId, now: NowDep) -> Response:
    return await _user_form(request, now, user_id, "rename", None)


@router.post("/users/{user_id}/rename", response_class=HTMLResponse)
async def rename_user(request: Request, user_id: UserId, now: NowDep) -> Response:
    name = (await _form(request)).get("name", "").strip()
    api: ApiClient = request.app.state.api
    try:
        await api.rename_user(user_id, name)
    except ApiError as err:
        return await _user_form(request, now, user_id, "rename", name, _said(err))
    return _moved(request, "/users")


@router.get("/users/{user_id}/password", response_class=HTMLResponse)
async def reset_dialog(request: Request, user_id: UserId, now: NowDep) -> Response:
    return await _user_form(request, now, user_id, "reset", None)


@router.post("/users/{user_id}/password", response_class=HTMLResponse)
async def reset_password(request: Request, user_id: UserId, now: NowDep) -> Response:
    password = (await _form(request)).get("password", "")
    api: ApiClient = request.app.state.api
    try:
        await api.reset_password(user_id, password)
    except ApiError as err:
        return await _user_form(request, now, user_id, "reset", None, _said(err))
    return _moved(request, "/users")


async def _confirm(
    request: Request, now: int, user_id: str, act: Confirm, refusal: str = ""
) -> Response:
    user = await _one_user(request, user_id)
    if isinstance(user, Response):
        return user
    return await _user_overlay(
        request,
        now,
        "user_confirm.html",
        user=user,
        act=act,
        subject=accounts.user_subject(user),
        refusal=refusal,
    )


@router.get("/users/{user_id}/{act}", response_class=HTMLResponse)
async def confirm_dialog(request: Request, user_id: UserId, act: Confirm, now: NowDep) -> Response:
    return await _confirm(request, now, user_id, act)


# The api decides and audits a refusal; the confirm only asks, it never answers for it.
@router.post("/users/{user_id}/{act}", response_class=HTMLResponse)
async def act_on_user(
    request: Request, user_id: UserId, act: Literal["disable", "delete", "enable"], now: NowDep
) -> Response:
    api: ApiClient = request.app.state.api
    try:
        if act == "delete":
            await api.delete_user(user_id)
        else:
            await api.switch_user(user_id, act)
    except ApiError as err:
        if err.status != HTTPStatus.CONFLICT or act == "enable":
            return failed_overlay(request, PAGES["users"], err)
        return await _confirm(request, now, user_id, act, str(err))
    return _moved(request, "/users")


async def _all(api: ApiClient) -> tuple[list[Row], list[Row], list[str]]:
    users, groups, features = await asyncio.gather(api.users(), api.groups(), api.features())
    return users, groups, features


def _group_list(
    users: list[Row],
    groups: list[Row],
    now: int,
    state: accounts.GroupState = "all",
    query: str = "",
) -> dict[str, object]:
    shown = accounts.shown_groups(groups, state, query)
    return {
        "groups": accounts.group_rows(shown, users, now),
        "group_filters": accounts.GROUP_FILTERS,
        "group_columns": accounts.GROUP_COLUMNS,
        "groups_note": accounts.GROUPS_NOTE,
        "state": state,
        "query": query,
    }


@router.get("/groups", response_class=HTMLResponse)
async def group_shelf(
    request: Request, now: NowDep, state: GroupStateQuery = "all", q: SearchQuery = ""
) -> HTMLResponse:
    try:
        users, groups, features = await _all(request.app.state.api)
    except ApiError as err:
        return failed(request, PAGES["groups"], err)
    return render(
        request,
        PAGES["groups"],
        accounts.groups_shelf(users, groups, features),
        template="partials/groups_body.html" if wants_fragment(request) else "groups.html",
        **_group_list(users, groups, now, state, q),
    )


async def _group_overlay(
    request: Request,
    now: int,
    partial: str,
    group_id: str | None = None,
    chosen: list[str] | None = None,
    name: str | None = None,
    **context: object,
) -> Response:
    api: ApiClient = request.app.state.api
    try:
        users, groups, features = await _all(api)
        group = await api.group(group_id) if group_id else None
    except ApiError as err:
        return failed_overlay(request, PAGES["groups"], err)
    return render(
        request,
        PAGES["groups"],
        accounts.groups_shelf(users, groups, features),
        template="account_overlay.html" if wants_fragment(request) else "groups_overlay_page.html",
        **_group_list(users, groups, now),
        partial=f"partials/{partial}",
        form=accounts.group_form(group, users, chosen, name),
        name_hint=accounts.NAME_HINT,
        **context,
    )


def _chosen(fields: list[tuple[str, str]]) -> list[str]:
    return [value for key, value in fields if key == "feature" and value in accounts.FEATURES]


async def _fields(request: Request) -> tuple[str, list[str]]:
    fields = await _body(request, MAX_FORM_BYTES)
    name = next((value for key, value in fields if key == "name"), "").strip()
    return name, _chosen(fields)


@router.get("/groups/_new", response_class=HTMLResponse)
async def new_group(request: Request, now: NowDep) -> Response:
    return await _group_overlay(request, now, "group_form.html", notice="")


@router.post("/groups/_new", response_class=HTMLResponse)
async def create_group(request: Request, now: NowDep) -> Response:
    name, chosen = await _fields(request)
    api: ApiClient = request.app.state.api
    try:
        created = await api.create_group(name, chosen)
    except ApiError as err:
        return await _group_overlay(
            request, now, "group_form.html", chosen=chosen, name=name, notice=_said(err)
        )
    return _moved(request, f"/groups/{created['id']}")


@router.get("/groups/{group_id}", response_class=HTMLResponse)
async def group_dialog(request: Request, group_id: GroupId, now: NowDep) -> Response:
    return await _group_overlay(request, now, "group_form.html", group_id, notice="")


@router.post("/groups/{group_id}", response_class=HTMLResponse)
async def change_group(request: Request, group_id: GroupId, now: NowDep) -> Response:
    name, chosen = await _fields(request)
    api: ApiClient = request.app.state.api
    try:
        await api.change_group(group_id, name, chosen)
    except ApiError as err:
        return await _group_overlay(
            request, now, "group_form.html", group_id, chosen, name, notice=_said(err)
        )
    return _moved(request, "/groups")


# A member changes at once and only the members field is drawn again, so unsaved edits stay.
@router.post("/groups/{group_id}/members", response_class=HTMLResponse)
async def change_member(request: Request, group_id: GroupId, now: NowDep) -> Response:
    fields = await _form(request)
    user_id, act = fields.get("user_id", ""), fields.get("act", "add")
    api: ApiClient = request.app.state.api
    notice = ""
    try:
        if not user_id.startswith("usr_"):
            notice = "Pick a user first."
        elif act == "remove":
            await api.remove_member(group_id, user_id)
        else:
            await api.add_member(group_id, user_id)
    except ApiError as err:
        notice = str(err)
    try:
        group, users = await asyncio.gather(api.group(group_id), api.users())
    except ApiError as err:
        return failed_overlay(request, PAGES["groups"], err)
    templates = request.app.state.templates
    response: Response = templates.TemplateResponse(
        request,
        "partials/group_members.html",
        {"form": accounts.group_form(group, users), "member_notice": notice},
    )
    return response


@router.get("/groups/{group_id}/delete", response_class=HTMLResponse)
async def delete_group_confirm(request: Request, group_id: GroupId, now: NowDep) -> Response:
    return await _group_overlay(request, now, "group_delete.html", group_id, refusal="")


@router.post("/groups/{group_id}/delete", response_class=HTMLResponse)
async def delete_group(request: Request, group_id: GroupId, now: NowDep) -> Response:
    api: ApiClient = request.app.state.api
    try:
        await api.delete_group(group_id)
    except ApiError as err:
        if err.status != HTTPStatus.CONFLICT:
            return failed_overlay(request, PAGES["groups"], err)
        return await _group_overlay(request, now, "group_delete.html", group_id, refusal=str(err))
    return _moved(request, "/groups")
