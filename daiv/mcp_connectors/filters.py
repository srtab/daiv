from __future__ import annotations

from functools import cached_property

from django.db.models import Q
from django.utils.translation import gettext_lazy as _

import django_filters

from accounts.models import User
from mcp_connectors.models import MCPServer

SCOPE_CHOICES = (("global", _("Global")), ("personal", _("Personal")))


class MCPServerFilter(django_filters.FilterSet):
    """The single server list's query: what the viewer may see, narrowed by ``q``, ``scope``
    and (admins only) ``owner``. A member's URL search never reaches a global server's URL."""

    q = django_filters.CharFilter(method="filter_search")
    owner = django_filters.CharFilter(method="filter_owner")
    # ``qs`` applies the scope on top of ``qs_without_scope``, which the scope tabs count.
    scope = django_filters.ChoiceFilter(choices=SCOPE_CHOICES, method=lambda queryset, name, value: queryset)

    class Meta:
        model = MCPServer
        fields: list[str] = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        user = self.request.user
        self.for_admin = bool(user.is_authenticated and user.is_admin)
        self._own = Q(scope=MCPServer.Visibility.USER, user=user)
        if not self.for_admin:
            self.filters.pop("owner", None)
            self.queryset = self.queryset.filter(Q(scope=MCPServer.Visibility.GLOBAL) | self._own)
        self.queryset = self.queryset.order_by("name", "scope")

    def filter_search(self, queryset, name, value):
        term = value.strip()
        if not term:
            return queryset
        url = Q(url__icontains=term)
        match = Q(name__icontains=term) | Q(description__icontains=term) | (url if self.for_admin else self._own & url)
        return queryset.filter(match)

    def filter_owner(self, queryset, name, value):
        if self.owner_user is None:
            return queryset
        return queryset.filter(
            Q(scope=MCPServer.Visibility.GLOBAL) | Q(scope=MCPServer.Visibility.USER, user=self.owner_user)
        )

    def cleaned(self, name: str) -> str:
        """``name``'s cleaned value, kept when another parameter is invalid; "" when absent or invalid."""
        if not self.is_bound:
            return ""
        self.form.is_valid()
        return self.form.cleaned_data.get(name) or ""

    @cached_property
    def owner_user(self) -> User | None:
        """The active user ``owner`` names (``me`` is the viewer), or None when it names no one."""
        raw = self.cleaned("owner")
        if raw == "me":
            return self.request.user
        if not raw.isdecimal():
            return None
        return User.objects.filter(pk=int(raw), is_active=True).first()

    @property
    def qs_without_scope(self):
        return super().qs

    @cached_property
    def qs(self):
        scope = self.cleaned("scope")
        if scope == "global":
            return self.qs_without_scope.filter(scope=MCPServer.Visibility.GLOBAL)
        if scope == "personal":
            return self.qs_without_scope.filter(scope=MCPServer.Visibility.USER)
        return self.qs_without_scope
