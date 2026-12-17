import logging

from django.http import HttpRequest  # noqa: TC002 - required at runtime by Django Ninja

from asgiref.sync import async_to_sync
from ninja import Router
from ninja.errors import HttpError
from ninja.security import django_auth

from automation.api.schemas import AgentDefaultResponse, AgentModelsResponse, ProviderInfo
from automation.picker.context import enabled_providers, provider_label, provider_label_for
from automation.picker.defaults import AgentDefault
from automation.picker.model_catalog.service import fetch_catalog
from codebase.authorization import can_view

logger = logging.getLogger("daiv.automation")

router = Router(tags=["automation"])


@router.get("/agent/models", response=AgentModelsResponse, auth=django_auth, url_name="agent_models")
def agent_models(request: HttpRequest) -> AgentModelsResponse:
    """Return the model catalog for the agent picker.

    Disabled providers are filtered out. HTTP 200 even when individual
    providers errored — the per-provider error lives in the payload.
    """
    enabled_rows = enabled_providers()
    catalog = async_to_sync(fetch_catalog)(enabled_rows)

    return AgentModelsResponse(
        providers=[ProviderInfo(slug=row.slug, label=provider_label(row)) for row in enabled_rows], catalog=catalog
    )


@router.get("/agent/default", response=AgentDefaultResponse, auth=django_auth, url_name="agent_default")
def agent_default(request: HttpRequest, repo: str) -> AgentDefaultResponse:
    """The model and thinking level a run on ``repo`` gets while nobody picks one."""
    if not can_view(request.user, repo):  # ty: ignore[invalid-argument-type]
        raise HttpError(404, "Repository not found")
    try:
        default = AgentDefault.for_repository(repo)
    except Exception as err:
        logger.exception("Couldn't read the default model of repository %s", repo)
        raise HttpError(503, "Couldn't read the repository's default model.") from err
    return AgentDefaultResponse(
        source=default.source,  # ty: ignore[invalid-argument-type]
        model=default.model,
        provider=provider_label_for(default.model),
        thinking_level=default.thinking_level,
        usable=default.usable,
    )
