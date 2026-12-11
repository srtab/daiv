from __future__ import annotations

from functools import cached_property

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

    @cached_property
    def qs_without_scope(self):
        user = self.request.user
        qs = self.queryset.all()
        own = Q(scope=MCPServer.Visibility.USER, user=user)
        if self.for_admin:
            if self.owner_user is not None:
                qs = qs.filter(
                    Q(scope=MCPServer.Visibility.GLOBAL) | Q(scope=MCPServer.Visibility.USER, user=self.owner_user)
                )
        else:
            qs = qs.filter(Q(scope=MCPServer.Visibility.GLOBAL) | own)
        term = self.cleaned("q").strip()
        if term:
            match = Q(name__icontains=term) | Q(description__icontains=term)
            if self.for_admin:
                match |= Q(url__icontains=term)
            else:
                match |= own & Q(url__icontains=term)
            qs = qs.filter(match)
        return qs.order_by("name", "scope")

    @cached_property
    def qs(self):
        qs = self.qs_without_scope
        scope = self.cleaned("scope")
        if scope == "global":
            return qs.filter(scope=MCPServer.Visibility.GLOBAL)
        if scope == "personal":
            return qs.filter(scope=MCPServer.Visibility.USER)
        return qs
