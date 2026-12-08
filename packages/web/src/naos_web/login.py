import time
from contextlib import suppress
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from naos_web.client import ApiClient, ApiError
from naos_web.routes import _form
from naos_web.sessions import COOKIE, Session, Sessions, current, safe_next

router = APIRouter()

NextQuery = Annotated[str, Query(max_length=2048)]
LOGIN_NOTE = "Personal accounts only. A session lasts up to 12 hours."
FORCED_NOTE = "{name} signed in with a temporary password. Nothing else opens until it is changed."
CHANGE_NOTE = "Every other session of {name} ends when the password changes."


def _page(request: Request, template: str, status: int = 200, **context: object) -> HTMLResponse:
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(request, template, context, status_code=status)


def _field(form: dict[str, str], key: str, limit: int) -> str:
    return form.get(key, "")[:limit]


def _held() -> Session:
    session = current.get()
    if session is None:
        raise RuntimeError("the gate lets no request through without a session")
    return session


def _login_page(
    request: Request, target: str, name: str = "", notice: str = "", status: int = 200
) -> HTMLResponse:
    return _page(
        request,
        "login.html",
        status,
        title="Sign in",
        note=LOGIN_NOTE,
        next=target,
        name=name,
        notice=notice,
    )


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: NextQuery = "/runs") -> HTMLResponse:
    return _login_page(request, safe_next(next))


@router.post("/login", response_class=HTMLResponse)
async def log_in(request: Request) -> Response:
    form = await _form(request)
    name = _field(form, "name", 64).strip().lower()
    target = safe_next(_field(form, "next", 2048))
    api: ApiClient = request.app.state.api
    sessions: Sessions = request.app.state.sessions
    try:
        issued = await api.login(name, _field(form, "password", 1024))
        me = await api.me(issued.credential)
    except ApiError as err:
        return _login_page(request, target, name, str(err), err.status or 502)
    old = sessions.get(request.cookies.get(COOKIE), int(time.time()))
    if old is not None:
        sessions.end(old)
    session = sessions.start(me, issued.credential, int(time.time()))
    where = f"/password?next={quote(target, safe='/')}" if session.must_change else target
    response = RedirectResponse(where, status_code=303)
    response.set_cookie(
        COOKIE,
        session.id,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        path="/",
    )
    return response


def _password_page(
    request: Request, session: Session, target: str, notice: str = "", status: int = 200
) -> HTMLResponse:
    forced = session.must_change
    return _page(
        request,
        "password.html",
        status,
        title="Choose your own password" if forced else "Change your password",
        note=(FORCED_NOTE if forced else CHANGE_NOTE).format(name=session.name),
        forced=forced,
        next=target,
        notice=notice,
    )


@router.get("/password", response_class=HTMLResponse)
def password_page(request: Request, next: NextQuery = "/runs") -> HTMLResponse:
    return _password_page(request, _held(), safe_next(next))


@router.post("/password", response_class=HTMLResponse)
async def change_password(request: Request) -> Response:
    session = _held()
    form = await _form(request)
    target = safe_next(_field(form, "next", 2048))
    new = _field(form, "new", 1024)
    if new != _field(form, "repeat", 1024):
        return _password_page(request, session, target, "The two new passwords differ.", 422)
    api: ApiClient = request.app.state.api
    try:
        await api.change_password(session, _field(form, "current", 1024), new)
    except ApiError as err:
        if err.status == 401:
            session.ended = True
        return _password_page(request, session, target, str(err), err.status or 502)
    return RedirectResponse(target, status_code=303)


@router.post("/logout")
async def log_out(request: Request) -> Response:
    session = _held()
    api: ApiClient = request.app.state.api
    with suppress(ApiError):
        await api.logout(session)
    sessions: Sessions = request.app.state.sessions
    sessions.end(session)
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(COOKIE, path="/")
    return response
