from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING, Any, cast

import django_filters

from accounts.owners import OwnerPicker
from core.filters import ParamFilterSet
from plugins.models import Plugin

if TYPE_CHECKING:
    from django.http import HttpRequest

    from accounts.models import User
    from plugins.models import PluginQuerySet


class PluginFilter(ParamFilterSet):
    """Every plugin the viewer may see. An admin may narrow it to one ``owner``'s personal plugins."""

    owner = django_filters.CharFilter(method="filter_owner")

    class Meta:
        model = Plugin
        fields: list[str] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.viewer = cast("User", cast("HttpRequest", self.request).user)
        if not self.viewer.is_admin:
            del self.filters["owner"]
        self.queryset = self.queryset.visible_to(self.viewer).order_by("name", "scope", "pk")

    def filter_owner(self, queryset: PluginQuerySet, name: str, value: str) -> PluginQuerySet:
        return queryset.filter(user=self.owner_user) if self.owner_user else queryset

    @cached_property
    def owner_user(self) -> User | None:
        return OwnerPicker.named(self.cleaned("owner"), self.viewer)
