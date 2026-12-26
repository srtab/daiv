from __future__ import annotations

from typing import TYPE_CHECKING, Any

from accounts.filters import OwnerFilterSet
from plugins.models import Plugin

if TYPE_CHECKING:
    from plugins.models import PluginQuerySet


class PluginFilter(OwnerFilterSet):
    """Every plugin the viewer may see. An admin may narrow it to one ``owner``'s personal plugins."""

    class Meta:
        model = Plugin
        fields: list[str] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.queryset = self.queryset.visible_to(self.viewer).order_by("name", "scope", "pk")

    def filter_owner(self, queryset: PluginQuerySet, name: str, value: str) -> PluginQuerySet:
        return queryset.filter(user=self.owner_user) if self.owner_user else queryset
