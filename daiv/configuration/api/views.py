from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import transaction

from ninja import Router, Schema
from ninja.errors import HttpError
from ninja.security import django_auth

from accounts.api.views import service_account_for_admin
from configuration.forms import ServiceAccountModelForm

if TYPE_CHECKING:
    from django.http import HttpRequest

configuration_router = Router(tags=["configuration"], auth=django_auth)


class ServiceAccountModelIn(Schema):
    agent_model: str = ""
    agent_thinking_level: str = ""


class ServiceAccountModelOut(Schema):
    agent_model: str
    agent_thinking_level: str
    cant_run: bool


@configuration_router.patch(
    "/service-accounts/{pk}/model", response=ServiceAccountModelOut, url_name="service_account_model_update"
)
def service_account_model_update(request: HttpRequest, pk: int, payload: ServiceAccountModelIn):
    """Set or clear a service account's default model and thinking level, from its page; both empty is "use the
    default". A model DAIV can't use now is refused with 422 and the saved defaults stay."""
    account = service_account_for_admin(request, pk)
    form = ServiceAccountModelForm(
        {"default_agent_model": payload.agent_model, "default_agent_thinking_level": payload.agent_thinking_level},
        instance=account,
    )
    if not form.is_valid():
        raise HttpError(422, str(next(iter(form.errors.values()))[0]))
    with transaction.atomic():
        account = form.save()
    return {
        "agent_model": account.default_agent_model,
        "agent_thinking_level": account.default_agent_thinking_level,
        "cant_run": account.cant_run,
    }
