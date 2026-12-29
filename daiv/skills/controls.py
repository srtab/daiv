"""What whoever may change a skill gets in its row and on its page, and what the dialogs ask first."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Self

from django.urls import reverse
from django.utils.translation import gettext

from core.models import LoadStatus
from skills.catalog import SkillOrigin
from skills.wording import SkillWording

if TYPE_CHECKING:
    from django.utils.safestring import SafeString

    from accounts.models import User
    from skills.catalog import CatalogSkill, SkillCatalog


@dataclass(frozen=True)
class SkillDialogs:
    """What the dialogs about ``skill``, one of ``catalog``'s, say."""

    skill: CatalogSkill
    catalog: SkillCatalog

    @property
    def disable_title(self) -> SafeString:
        if self._instead is not None:
            return self._text(gettext("Disable this {name} for everyone?"))
        return self._text(gettext("Disable {name} for everyone?"))

    @property
    def disable_body(self) -> SafeString:
        if self._instead is None:
            return self._text(
                gettext(
                    "Runs that start from now on won’t load it, and DAIV answers /{name} by saying it’s disabled. You "
                    "can turn it on again here."
                )
            )
        if self._instead.origin == SkillOrigin.MOUNTED:
            return self._text(gettext("Runs that start from now on load the {name} installed on the server instead."))
        return self._text(gettext("Runs that start from now on load DAIV’s built-in {name} instead."))

    @property
    def delete_title(self) -> SafeString:
        if self.skill.is_personal:
            return self._text(gettext("Delete {name}?"))
        return self._text(gettext("Delete {name} for everyone?"))

    @property
    def delete_body(self) -> SafeString:
        texts = [gettext("Runs that start from now on won’t load it. Download it first if you may need it.")]
        if self._instead is not None:
            if self._instead.origin == SkillOrigin.MOUNTED:
                texts.append(gettext("The {name} installed on the server loads again."))
            else:
                texts.append(gettext("DAIV’s built-in {name} loads again."))
        return self._text(*texts)

    @cached_property
    def _instead(self) -> CatalogSkill | None:
        return self.catalog.replaced_by(self.skill)

    def _text(self, *texts: str) -> SafeString:
        return SkillWording.with_name(self.skill.name, *texts)


@dataclass(frozen=True)
class SkillSwitch:
    """The switch of ``skill``: it asks for a status, and never flips the one there is."""

    skill: CatalogSkill
    dialogs: SkillDialogs

    @classmethod
    def of(cls, skill: CatalogSkill, catalog: SkillCatalog, viewer: User) -> Self | None:
        """``None`` when ``viewer`` may not switch ``skill``."""
        if not skill.is_owned_by(viewer) or skill.is_always_on:
            return None
        return cls(skill, SkillDialogs(skill, catalog))

    @property
    def url(self) -> str:
        return reverse("skills:status", kwargs=self.skill.address)

    @property
    def is_on(self) -> bool:
        return self.skill.status == LoadStatus.ACTIVE

    @property
    def wanted(self) -> LoadStatus:
        return LoadStatus.DISABLED if self.is_on else LoadStatus.ACTIVE

    @property
    def asks(self) -> bool:
        """Whether other people's runs lose the skill."""
        return not self.skill.is_personal and self.skill.loads
