"""Why a skill doesn't load, worded for its row in the list and for its page."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext

from skills.catalog import SkillOrigin

if TYPE_CHECKING:
    from django.utils.safestring import SafeString

    from skills.catalog import CatalogSkill, SkillCatalog


@dataclass(frozen=True)
class LoadProblem:
    """What keeps ``skill`` from loading: another one that has its name, else its lost files.

    Args:
        skill: The skill.
        catalog: The skills it is one of.
        owner: Whose personal skill it is, by name; empty when it is the reader's own, or shared.
    """

    skill: CatalogSkill
    catalog: SkillCatalog
    owner: str = ""

    @classmethod
    def of(cls, skill: CatalogSkill, catalog: SkillCatalog, *, owner: str = "") -> Self | None:
        """``None`` when neither keeps it from loading."""
        return cls(skill, catalog, owner) if skill.taken_by is not None or not skill.has_files else None

    @property
    def is_shadowed(self) -> bool:
        return self.skill.taken_by is not None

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
        name = format_html("<code>{}</code>", self.skill.name)
        texts = self._shadowed_texts() if self.is_shadowed else self._lost_texts()
        return format_html_join(" ", "{}", ((format_html(text, name=name, owner=self.owner),) for text in texts))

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
        texts = [gettext("This skill’s files are missing, so no run loads it.")]
        if self.skill.is_personal:
            return texts
        instead = self.catalog.loading.get(self.skill.name)
        if instead is not None and instead.origin == SkillOrigin.BUILTIN:
            texts.append(gettext("Runs load DAIV’s built-in {name} instead."))
        elif instead is not None:
            texts.append(gettext("Runs load the {name} installed on the server instead."))
        return texts
