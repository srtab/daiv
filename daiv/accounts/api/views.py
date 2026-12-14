from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404

from ninja import Router, Schema
from ninja.errors import HttpError
from ninja.security import django_auth

from accounts.forms import ServiceAccountNameForm
from accounts.models import User

if TYPE_CHECKING:
    from django.http import HttpRequest

users_router = Router(tags=["users"], auth=django_auth)


class ServiceAccountIn(Schema):
    name: str | None = None
    is_active: bool | None = None


class ServiceAccountOut(Schema):
    name: str
    is_active: bool


@users_router.patch("/service-accounts/{pk}", response=ServiceAccountOut, url_name="service_account_update")
def service_account_update(request: HttpRequest, pk: int, payload: ServiceAccountIn):
    """Rename a service account or switch it on or off, from its page. Other keys, a role or an email, are ignored."""
    if not request.auth.is_admin:  # ty: ignore[missing-attribute]
        raise HttpError(403, "Admin required")
    account = get_object_or_404(User.objects.service_accounts(), pk=pk)
    fields = []
    if payload.name is not None:
        form = ServiceAccountNameForm({"name": payload.name}, account=account)
        if not form.is_valid():
            raise HttpError(422, str(form.errors["name"][0]))
        account.name = form.cleaned_data["name"]
        fields.append("name")
    if payload.is_active is not None:
        account.is_active = payload.is_active
        fields.append("is_active")
    if fields:
        try:
            with transaction.atomic():
                account.save(update_fields=fields)
        except IntegrityError:
            message = ServiceAccountNameForm(account=account).taken_message(account.name)
            if message is None:
                raise
            raise HttpError(422, message) from None
    return {"name": account.name, "is_active": account.is_active}
