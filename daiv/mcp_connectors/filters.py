from __future__ import annotations

from django import forms
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

import django_filters

from accounts.models import User
from mcp_connectors.models import MCPServer

SCOPE_CHOICES = (("global", _("Global")), ("personal", _("Personal")))


class MCPServerFilter(django_filters.FilterSet):
    """The single server list's query: what the viewer may see, narrowed by ``q``, ``scope``
    and (admins only) ``owner``. A member's URL search never reaches a global server's URL."""

    q = django_filters.CharFilter(method="filter_noop")
    scope = django_filters.ChoiceFilter(choices=SCOPE_CHOICES, method="filter_noop")
    owner = django_filters.CharFilter(method="filter_noop", widget=forms.Select)

    class Meta:
        model = MCPServer
        fields: list[str] = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        user = getattr(self.request, "user", None)
        self.for_admin = bool(user is not None and user.is_authenticated and user.is_admin)
        if not self.for_admin:
            self.filters.pop("owner", None)

    def filter_noop(self, queryset, name, value):
        return queryset

    def _cleaned(self, name: str) -> str:
        if not self.is_bound or not self.form.is_valid():
            return ""
        return self.form.cleaned_data.get(name) or ""

    def _owner_pk(self) -> int | None:
        raw = self._cleaned("owner")
        if raw == "me":
            return self.request.user.pk
        if not raw.isdecimal():
            return None
        pk = int(raw)
        return pk if User.objects.filter(pk=pk, is_active=True).exists() else None

    @property
    def qs_without_scope(self):
        user = self.request.user
        qs = self.queryset.all()
        own = Q(scope=MCPServer.Visibility.USER, user=user)
        if self.for_admin:
            owner_pk = self._owner_pk()
            if owner_pk is not None:
                qs = qs.filter(Q(scope=MCPServer.Visibility.GLOBAL) | Q(scope=MCPServer.Visibility.USER, user=owner_pk))
        else:
            qs = qs.filter(Q(scope=MCPServer.Visibility.GLOBAL) | own)
        term = self._cleaned("q").strip()
        if term:
            match = Q(name__icontains=term) | Q(description__icontains=term)
            if self.for_admin:
                match |= Q(url__icontains=term)
            else:
                match |= own & Q(url__icontains=term)
            qs = qs.filter(match)
        return qs.order_by("name", "scope")

    @property
    def qs(self):
        qs = self.qs_without_scope
        scope = self._cleaned("scope")
        if scope == "global":
            return qs.filter(scope=MCPServer.Visibility.GLOBAL)
        if scope == "personal":
            return qs.filter(scope=MCPServer.Visibility.USER)
        return qs
