from __future__ import annotations

from functools import cached_property

from django.db.models import Count, Q
from django.utils.translation import gettext_lazy as _

import django_filters

from accounts.models import APIKey, Role, User
from accounts.owners import OwnerPicker
from core.filters import ParamFilterSet

SERVICE_ACCOUNT_FILTER = "service"


class OwnerFilterSet(ParamFilterSet):
    """A list of global and personal items, which an admin may narrow by ``owner``; the subclass's ``filter_owner``
    says how."""

    owner = django_filters.CharFilter(method="filter_owner")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.viewer = self.request.user  # ty: ignore[missing-union-attribute]
        if not self.viewer.is_admin:
            del self.filters["owner"]

    @cached_property
    def owner_user(self) -> User | None:
        return OwnerPicker.named(self.cleaned("owner"), self.viewer)


class APIKeyFilter(ParamFilterSet):
    """The API keys page's query: the viewer's own keys, or everyone's when an admin asks for ``scope=all``."""

    scope = django_filters.ChoiceFilter(
        choices=[("mine", _("Mine")), ("all", _("Everyone"))], method=lambda queryset, name, value: queryset
    )

    class Meta:
        model = APIKey
        fields: list[str] = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.viewer = self.request.user  # ty: ignore[missing-union-attribute]

    @cached_property
    def selected_scope(self) -> str:
        return "all" if self.viewer.is_admin and self.cleaned("scope") == "all" else "mine"

    def scope_counts(self) -> dict[str, int]:
        return self.queryset.aggregate(mine=Count("pk", filter=Q(user=self.viewer)), all=Count("pk"))

    @cached_property
    def qs(self):
        keys = super().qs.select_related("user").order_by("revoked", "-created")
        return keys if self.selected_scope == "all" else keys.filter(user=self.viewer)


class UserFilter(ParamFilterSet):
    q = django_filters.CharFilter(method="filter_search")
    # ``qs`` applies the role on top of ``qs_without_role``, which the role tabs count.
    role = django_filters.ChoiceFilter(
        choices=[*Role.choices, (SERVICE_ACCOUNT_FILTER, _("Service account"))],
        method=lambda queryset, name, value: queryset,
    )

    class Meta:
        model = User
        # All filters are declared above; disable auto-generation from model fields.
        fields: list[str] = []

    def filter_search(self, queryset, name, value):
        value = (value or "").strip()
        if not value:
            return queryset
        return queryset.filter(Q(name__icontains=value) | Q(email__icontains=value))

    @property
    def qs_without_role(self):
        return super().qs

    @cached_property
    def qs(self):
        """Service accounts have the member role, so Member lists people only."""
        role = self.cleaned("role")
        if not role:
            return self.qs_without_role
        if role == SERVICE_ACCOUNT_FILTER:
            return self.qs_without_role.service_accounts()
        return self.qs_without_role.people().filter(role=role)
