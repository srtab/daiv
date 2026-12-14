from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext

from ninja import Router, Schema
from ninja.errors import HttpError
from ninja.security import django_auth
from pydantic import StringConstraints

from accounts.forms import ServiceAccountNameForm
from accounts.models import User
from codebase.base import RepoId, normalize_repo_id
from codebase.exceptions import RepositoryNotCataloguedError
from codebase.models import ServiceAccountRepository

if TYPE_CHECKING:
    from django.http import HttpRequest

users_router = Router(tags=["users"], auth=django_auth)


class ServiceAccountIn(Schema):
    name: str | None = None
    is_active: bool | None = None


class ServiceAccountOut(Schema):
    name: str
    is_active: bool


class ServiceAccountRepositoryIn(Schema):
    repo_id: Annotated[RepoId, StringConstraints(max_length=255)]


class ServiceAccountRepositoryOut(Schema):
    repo_id: str
    reachable: bool


def _service_account_for_admin(request: HttpRequest, pk: int) -> User:
    """The service account ``pk``, for an admin: 403 for anyone else, 404 when ``pk`` is not a service account."""
    if not request.auth.is_admin:  # ty: ignore[missing-attribute]
        raise HttpError(403, "Admin required")
    return get_object_or_404(User.objects.service_accounts(), pk=pk)


@users_router.patch("/service-accounts/{pk}", response=ServiceAccountOut, url_name="service_account_update")
def service_account_update(request: HttpRequest, pk: int, payload: ServiceAccountIn):
    """Rename a service account or switch it on or off, from its page. Other keys, a role or an email, are ignored."""
    account = _service_account_for_admin(request, pk)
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


@users_router.post(
    "/service-accounts/{pk}/repositories",
    response={201: ServiceAccountRepositoryOut},
    url_name="service_account_repository_add",
)
def service_account_repository_add(request: HttpRequest, pk: int, payload: ServiceAccountRepositoryIn):
    """List a repository on a service account, from its page; listing it again changes nothing. A repository DAIV's
    fresh catalog does not hold is refused with 422."""
    account = _service_account_for_admin(request, pk)
    try:
        ServiceAccountRepository.objects.add(account, payload.repo_id)
    except RepositoryNotCataloguedError:
        message = gettext("DAIV can't reach %(repo_id)s, so %(name)s can't list it.")
        raise HttpError(422, message % {"repo_id": payload.repo_id, "name": account.name}) from None
    return 201, {"repo_id": payload.repo_id, "reachable": True}


@users_router.delete(
    "/service-accounts/{pk}/repositories", response={204: None}, url_name="service_account_repository_remove"
)
def service_account_repository_remove(request: HttpRequest, pk: int, repo_id: str):
    """Take ``repo_id`` off a service account's list; one it doesn't list is already off."""
    account = _service_account_for_admin(request, pk)
    ServiceAccountRepository.objects.remove(account, normalize_repo_id(repo_id))
    return 204, None
