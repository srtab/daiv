from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib.auth import get_user_model
from django.db.models import Q

from accounts.models import Role

if TYPE_CHECKING:
    from accounts.models import User
    from plugins.models import Plugin


class OwnerLock:
    """Keeps whatever else would name a plugin of the same owner waiting until the transaction ends. It is taken before
    any plugin's row."""

    @classmethod
    def of_person(cls, person: User) -> None:
        cls._lock(Q(pk=person.pk))

    @classmethod
    def of_admins(cls, *people: User) -> None:
        """Lock the admins, who own the global plugins as one group, and ``people``."""
        cls._lock(Q(role=Role.ADMIN) | Q(pk__in=[person.pk for person in people]))

    @classmethod
    def for_update_of(cls, plugin: Plugin) -> None:
        """Lock what an update of ``plugin`` needs: one from a marketplace, always global, may take a new name."""
        if plugin.is_from_marketplace:
            cls.of_admins()

    @staticmethod
    def _lock(owners: Q) -> None:
        people = get_user_model().objects.select_for_update(no_key=True).order_by("pk")
        list(people.filter(owners).values_list("pk", flat=True))
