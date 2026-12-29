from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from django.db import models
from django.utils.translation import pgettext_lazy

import django_filters

from core.filters import ParamFilterSet
from core.models import LoadStatus
from skills.models import Skill

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from skills.catalog import CatalogSkill


class SkillState(models.TextChoices):
    """What the list says of a skill: the status a person set, or that another skill has its name."""

    ACTIVE = LoadStatus.ACTIVE.value, LoadStatus.ACTIVE.label
    DISABLED = LoadStatus.DISABLED.value, LoadStatus.DISABLED.label
    SHADOWED = "shadowed", pgettext_lazy("skill", "Shadowed")

    @classmethod
    def of(cls, skill: CatalogSkill) -> SkillState:
        return cls.SHADOWED if skill.is_shadowed else cls(skill.status.value)

    @property
    def tone(self) -> str:
        """The ``status-dot-*`` / ``status-badge-*`` colour it shows in."""
        return "waiting" if self == SkillState.SHADOWED else LoadStatus(self.value).tone


class SkillFilter(ParamFilterSet):
    """Reads the list's parameters. ``SkillList`` applies them, since a built-in skill has no row to query.

    Args:
        data: The address's parameters.
        owners: The owners the viewer may pick, as (value, label) pairs.
    """

    PARAMS: ClassVar[tuple[str, ...]] = ("q", "status", "owner")

    q = django_filters.CharFilter()
    status = django_filters.ChoiceFilter(choices=SkillState.choices)
    owner = django_filters.ChoiceFilter()

    def __init__(self, data: Mapping[str, Any], *, owners: Sequence[tuple[str, str]]) -> None:
        super().__init__(data, queryset=Skill.objects.none())
        self.filters["owner"].extra["choices"] = owners

    @property
    def state(self) -> SkillState | None:
        value = self.cleaned("status")
        return SkillState(value) if value else None

    @property
    def is_active(self) -> bool:
        return any(self.cleaned(name) for name in self.PARAMS)
