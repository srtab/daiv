"""Why a skill doesn't load, worded for its row in the list and for its page."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Self

from django.utils.translation import gettext

from core.models import LoadStatus
from skills.catalog import SkillOrigin
from skills.wording import SkillWording

if TYPE_CHECKING:
    from django.utils.safestring import SafeString

    from accounts.models import User
    from skills.catalog import CatalogSkill, SkillCatalog


@dataclass(frozen=True)
class LoadNotice:
    """What the page says of ``skill``, one of ``catalog``'s."""

    skill: CatalogSkill
    catalog: SkillCatalog

    def _notice(self, texts: list[str], **names: str) -> SafeString:
        return SkillWording.with_name(self.skill.name, *texts, **names)

    @cached_property
    def _instead(self) -> str:
        """Which shared skill of the name runs load; empty when none."""
        instead = self.catalog.loading.get(self.skill.name)
        if instead is None or self.skill.is_personal:
            return ""
        if instead.origin == SkillOrigin.BUILTIN:
            return gettext("Runs load DAIV’s built-in {name} instead.")
        return gettext("Runs load the {name} installed on the server instead.")


class DisabledByAdmin(LoadNotice):
    """Why a skill for everyone doesn't load, for whoever can't turn it on."""

    @classmethod
    def of(cls, skill: CatalogSkill, catalog: SkillCatalog, viewer: User) -> Self | None:
        is_disabled = skill.status == LoadStatus.DISABLED and not skill.is_personal
        return cls(skill, catalog) if is_disabled and not viewer.is_admin else None

    @property
    def notice(self) -> SafeString:
        if self._instead:
            return self._notice([gettext("An admin disabled this skill."), self._instead])
        return self._notice([gettext("An admin disabled this skill for everyone, so no run loads it.")])


@dataclass(frozen=True)
class LoadProblem(LoadNotice):
    """What keeps ``skill`` from loading: another one that has its name, else its lost files.

    Args:
        skill: The skill.
        catalog: The skills it is one of.
        owner: Whose personal skill it is, by name; empty when it is the reader's own, or shared.
    """

    owner: str = ""

    @classmethod
    def of(cls, skill: CatalogSkill, catalog: SkillCatalog, *, owner: str = "") -> Self | None:
        """``None`` when neither keeps it from loading."""
        return cls(skill, catalog, owner) if skill.is_shadowed or not skill.has_files else None

    @property
    def is_shadowed(self) -> bool:
        return self.skill.is_shadowed

    @property
    def reason(self) -> str:
        """For its row."""
        if not self.is_shadowed:
            return gettext("Doesn’t load: its files are missing.")
        if self.skill.is_personal:
            if self.skill.taken_by == SkillOrigin.BUILTIN:
                return gettext("Doesn’t load: DAIV has a built-in skill with this name.")
            return gettext("Doesn’t load: everyone has a skill with this name.")
        if self.skill.taken_by == SkillOrigin.MOUNTED:
            return gettext("Doesn’t load: the one installed on the server replaces it.")
        return gettext("Doesn’t load: an admin’s skill replaces it.")

    @property
    def notice(self) -> SafeString:
        """For its page."""
        return self._notice(self._shadowed_texts() if self.is_shadowed else self._lost_texts(), owner=self.owner)

    def _shadowed_texts(self) -> list[str]:
        if self.skill.is_personal:
            return self._personal_shadowed_texts()
        if self.skill.taken_by == SkillOrigin.MOUNTED:
            return [
                gettext("The {name} installed on the server replaces this one."),
                gettext("Only whoever runs the server can remove it."),
            ]
        texts = [gettext("An admin’s skill named {name} replaces this one.")]
        if self.catalog.without_upload(self.skill.name) is self.skill:
            texts.append(gettext("It loads again if that one is disabled or deleted."))
        return texts

    def _personal_shadowed_texts(self) -> list[str]:
        is_builtin = self.skill.taken_by == SkillOrigin.BUILTIN
        if self.owner:
            if is_builtin:
                return [gettext("DAIV has a built-in skill named {name}, so {owner}’s doesn’t load.")]
            return [gettext("Everyone has a skill named {name}, so {owner}’s doesn’t load.")]
        if is_builtin:
            reason = gettext("DAIV has a built-in skill named {name}, so yours doesn’t load.")
        else:
            reason = gettext("Everyone has a skill named {name}, so yours doesn’t load.")
        return [reason, gettext("To use yours, rename it and upload it again.")]

    def _lost_texts(self) -> list[str]:
        reason = gettext("This skill’s files are missing, so no run loads it.")
        return [reason, self._instead] if self._instead else [reason]
