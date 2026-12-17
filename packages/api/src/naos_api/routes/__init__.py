from fastapi import APIRouter

from naos_api.routes.a2a_agents import router as _a2a_agents_router
from naos_api.routes.audit import router as _audit_router
from naos_api.routes.browser import router as browser_router
from naos_api.routes.browser import runner_router as runner_browser_router
from naos_api.routes.checkpoints import router as _checkpoints_router
from naos_api.routes.console import router as console_router
from naos_api.routes.console import runner_router as runner_console_router
from naos_api.routes.content import router as content_router
from naos_api.routes.content import runner_router as runner_content_router
from naos_api.routes.deps import (
    domain_error_handler,
    http_error_handler,
    internal_error_handler,
    validation_error_handler,
)
from naos_api.routes.direct_consoles import router as _direct_consoles_router
from naos_api.routes.grants import router as _grants_router
from naos_api.routes.images import router as _images_router
from naos_api.routes.mcp_servers import router as _mcp_servers_router
from naos_api.routes.policies import router as _policies_router
from naos_api.routes.profiles import router as _profiles_router
from naos_api.routes.runner import router as runner_router
from naos_api.routes.runners import router as _runners_router
from naos_api.routes.runs import router as _runs_router
from naos_api.routes.sandboxes import router as _sandboxes_router
from naos_api.routes.secrets import router as _secrets_router
from naos_api.routes.users import router as _users_router
from naos_api.routes.wake import runner_router as runner_wake_router

api_router = APIRouter()
api_router.include_router(_runs_router)
api_router.include_router(_checkpoints_router)
api_router.include_router(_grants_router)
api_router.include_router(_runners_router)
api_router.include_router(_direct_consoles_router)
api_router.include_router(_policies_router)
api_router.include_router(_profiles_router)
api_router.include_router(_sandboxes_router)
api_router.include_router(_images_router)
api_router.include_router(_secrets_router)
api_router.include_router(_mcp_servers_router)
api_router.include_router(_a2a_agents_router)
api_router.include_router(_audit_router)
api_router.include_router(_users_router)

__all__ = [
    "api_router",
    "browser_router",
    "console_router",
    "content_router",
    "domain_error_handler",
    "http_error_handler",
    "internal_error_handler",
    "validation_error_handler",
    "runner_browser_router",
    "runner_console_router",
    "runner_content_router",
    "runner_router",
    "runner_wake_router",
]
