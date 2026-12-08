import hashlib
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.responses import Response
from starlette.staticfiles import PathLike
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from naos_web import format
from naos_web.account_routes import router as account_router
from naos_web.client import ApiClient
from naos_web.guard import Guard
from naos_web.login import router as login_router
from naos_web.routes import router
from naos_web.sessions import Gate, Sessions, can, who
from naos_web.settings import get_settings

HERE = Path(__file__).parent


class Static(StaticFiles):
    """Every load revalidates, so a browser never runs the scripts of an older build."""

    def file_response(
        self,
        full_path: PathLike,
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = "no-cache"
        return response


def static_versions(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()[:12]
        for path in root.rglob("*")
        if path.is_file()
    }


def static_urls(root: Path) -> Callable[[str], str]:
    """A new build is a new url, so a copy cached before no-cache was sent is never run."""
    versions = static_versions(root)

    def static(path: str) -> str:
        return f"/static/{path}?v={versions[path]}"

    return static


def build_of(root: Path) -> str:
    """One id for every static file together: it changes with any script or style."""
    joined = "".join(
        f"{path}={version}\n" for path, version in sorted(static_versions(root).items())
    )
    return hashlib.sha256(joined.encode()).hexdigest()[:12]


class Built:
    """Names the build on every answer, so a page loaded before an upgrade can tell and reload;
    a page itself is revalidated like the static files."""

    def __init__(self, app: ASGIApp, build: str) -> None:
        self.app = app
        self.header = (b"x-naos-build", build.encode())

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def sending(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [*message.get("headers", []), self.header]
                if not any(name.lower() == b"cache-control" for name, _ in headers):
                    headers.append((b"cache-control", b"no-cache"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, sending)


def api_endpoint(api_base_url: str) -> str:
    return urlsplit(api_base_url).netloc or api_base_url


def api_attach_url(api_base_url: str) -> str:
    parts = urlsplit(api_base_url.rstrip("/"))
    scheme = "wss" if parts.scheme == "https" else "ws"
    return parts._replace(scheme=scheme).geturl()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await app.state.api.aclose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="naos web", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals["fmt"] = format
    templates.env.globals["static"] = static_urls(HERE / "static")
    build = build_of(HERE / "static")
    templates.env.globals["build"] = build
    templates.env.globals["can"] = can
    templates.env.globals["who"] = who
    app.state.templates = templates
    app.state.api_endpoint = api_endpoint(settings.api_base_url)
    app.state.api_attach_url = api_attach_url(settings.api_base_url)
    app.state.api = ApiClient(settings.api_url, settings.api_timeout_seconds)
    app.state.sessions = Sessions()
    app.mount("/static", Static(directory=HERE / "static"), name="static")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(login_router)
    app.include_router(account_router)
    app.include_router(router)
    app.add_middleware(Gate)
    app.add_middleware(Built, build=build)
    app.add_middleware(Guard, hosts=settings.allowed_hosts)
    return app
