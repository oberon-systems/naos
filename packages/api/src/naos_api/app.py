import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from fastapi import APIRouter, Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from sqlmodel import Session
from starlette.exceptions import HTTPException

from naos_api import schema, users
from naos_api.attempts import Attempts
from naos_api.auth import require_principal
from naos_api.body_limit import BodyLimit
from naos_api.browser_hub import BrowserHub
from naos_api.clock import now_ts
from naos_api.console_hub import ConsoleHub
from naos_api.content_hub import ContentHub
from naos_api.db import Database
from naos_api.errors import DomainError
from naos_api.no_nul import NoNul
from naos_api.no_store import NoStore
from naos_api.nonces import Nonces
from naos_api.routes import (
    api_router,
    browser_router,
    console_router,
    content_router,
    domain_error_handler,
    http_error_handler,
    internal_error_handler,
    runner_browser_router,
    runner_console_router,
    runner_content_router,
    runner_router,
    runner_wake_router,
    validation_error_handler,
)
from naos_api.routes.auth import router as auth_router
from naos_api.runners import expire_leases
from naos_api.settings import get_settings
from naos_api.wake import WakeHub, wake_runners

log = logging.getLogger(__name__)


# A request that fails validation answers a list; a refusal answers its code and an error id.
UNPROCESSABLE: dict[int | str, dict[str, Any]] = {
    422: {
        "description": "The request failed validation, or the API refused it",
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "detail": {"type": "array", "items": {"type": "object"}},
                        "error": {"type": "string"},
                        "error_id": {"type": "string"},
                    },
                }
            }
        },
    }
}


def build_v1_router(*routers: APIRouter) -> APIRouter:
    v1 = APIRouter(
        prefix="/api/v1",
        dependencies=[Depends(require_principal), Depends(wake_runners)],
        responses=UNPROCESSABLE,
    )
    for router in routers:
        v1.include_router(router)
    return v1


def sweep_leases(db: Database) -> list[str]:
    with Session(db.engine) as session:
        return expire_leases(session, now_ts())


async def _sweep_forever(db: Database, interval: int) -> None:
    while True:
        try:
            expired = await asyncio.to_thread(sweep_leases, db)
        except Exception:
            log.exception("lease sweep failed")
        else:
            if expired:
                log.warning("expired runner leases: %s", ", ".join(expired))
        await asyncio.sleep(interval)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    interval = get_settings().lease_sweep_interval_seconds
    sweep = asyncio.create_task(_sweep_forever(app.state.db, interval))
    try:
        yield
    finally:
        sweep.cancel()
        with suppress(asyncio.CancelledError):
            await sweep


def create_app() -> FastAPI:
    settings = get_settings()
    # No slash redirect: its absolute Location would echo the request's Host back.
    app = FastAPI(
        title="naos",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
        redirect_slashes=False,
    )
    app.state.db = Database(settings.database_url)
    app.state.console_hub = ConsoleHub()
    app.state.browser_hub = BrowserHub()
    app.state.content_hub = ContentHub()
    app.state.wake_hub = WakeHub()
    app.state.nonces = Nonces(settings.cache_url)
    app.state.attempts = Attempts(settings.cache_url)
    schema.ensure(app.state.db.engine, settings.database_auto_migrate)
    with Session(app.state.db.engine) as session:
        users.bootstrap(session, now_ts())
    app.add_exception_handler(DomainError, domain_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(HTTPException, http_error_handler)
    app.add_exception_handler(Exception, internal_error_handler)
    # BodyLimit wraps NoNul, so the body NoNul buffers is already bounded.
    app.add_middleware(NoNul)
    app.add_middleware(BodyLimit)
    app.add_middleware(NoStore)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(build_v1_router(api_router))
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(runner_router, prefix="/api/v1")
    # A websocket cannot pass the HTTP bearer check of the v1 router, so it carries its own.
    app.include_router(console_router, prefix="/api/v1")
    app.include_router(browser_router, prefix="/api/v1")
    app.include_router(runner_browser_router, prefix="/api/v1")
    app.include_router(runner_console_router, prefix="/api/v1")
    app.include_router(content_router, prefix="/api/v1")
    app.include_router(runner_content_router, prefix="/api/v1")
    app.include_router(runner_wake_router, prefix="/api/v1")
    return app
