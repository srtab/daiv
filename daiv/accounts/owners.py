"""The admins' filter by owner, for a list that shows people's personal items beside the global ones."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db.models import Count
from django.utils.translation import gettext as _

from accounts.models import User

if TYPE_CHECKING:
    from django.utils.functional import Promise


class OwnerPicker:
    """What ``accounts/_owner_picker.html`` shows, as its ``owner_picker``.

    Args:
        viewer: The admin who picks.
        owner: Whose items the list shows; ``None`` for everyone's.
        items: The name of the user's relation to their personal items.
        count_label: The lazy plural that names a ``%(count)d`` of those items.
    """

    def __init__(self, viewer: User, owner: User | None, *, items: str, count_label: str | Promise) -> None:
        self.viewer = viewer
        self.owner = owner
        self._items = items
        self._count_label = count_label

    @staticmethod
    def named(value: str, viewer: User) -> User | None:
        """The active user an ``owner`` parameter names (``me`` is ``viewer``), or None when it names no one."""
        if value == "me":
            return viewer
        if not value.isdecimal():
            return None
        return User.objects.filter(pk=int(value), is_active=True).first()

    @property
    def label(self) -> str:
        if self.owner is None:
            return _("Any owner")
        if self.owner.pk == self.viewer.pk:
            return _("Owner: you")
        return _("Owner: %(name)s") % {"name": self.owner.name or self.owner.email}

    def options(self, limit: int = 5) -> list[tuple[User, str]]:
        """Other active people with personal items, busiest first, each with their count."""
        owners = (
            User.objects
            .filter(is_active=True)
            .exclude(pk=self.viewer.pk)
            .annotate(items_count=Count(self._items))
            .filter(items_count__gt=0)
            .order_by("-items_count", "name")
        )
        return [
            (owner, self._count_label % {"count": owner.items_count})  # ty: ignore[missing-attribute]
            for owner in owners[:limit]
        ]
