from configuration.api.views import configuration_router
from dashboard.api.views import nav_router
from jobs.api.views import jobs_router
from mcp_api.api.views import oauth_router
from ninja import NinjaAPI
from notifications.api.views import router as notifications_router
from sessions.api.views import sessions_router, spend_router
from webhooks.api.router import router as webhooks_router

from accounts.api.views import users_router
from automation.api.views import router as automation_router
from chat.api.views import chat_router

from . import __version__

api = NinjaAPI(version=__version__, title="Daiv API", docs_url="/docs/", urls_namespace="api")
api.add_router("/automation", automation_router)
api.add_router("/codebase", webhooks_router)
api.add_router("/chat", chat_router)
api.add_router("/configuration", configuration_router)
api.add_router("/jobs", jobs_router)
api.add_router("/nav", nav_router)
api.add_router("/notifications", notifications_router)
api.add_router("/oauth", oauth_router)
api.add_router("/sessions", sessions_router)
api.add_router("/spend", spend_router)
api.add_router("/users", users_router)
