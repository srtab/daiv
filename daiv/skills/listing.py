"""The Skills page's list."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any, ClassVar

from django.urls import reverse
from django.utils.formats import number_format
from django.utils.text import Truncator
from django.utils.translation import gettext, ngettext, pgettext

from accounts.models import User
from core.site_settings import site_settings
from core.utils import short_model_name
from skills.catalog import SkillCatalog, SkillOrigin
from skills.constants import MAX_PERSONAL_SKILLS
from skills.controls import SkillDialogs, SkillSwitch
from skills.filters import SkillFilter, SkillState
from skills.load_problems import LoadProblem
from skills.models import SkillInvocation
from skills.services import site_model_entries
from skills.wording import SkillWording

if TYPE_CHECKING:
    from collections.abc import Mapping

    from django.utils.safestring import SafeString

    from core.site_settings import SiteSnapshot
    from skills.catalog import CatalogSkill


@dataclass(frozen=True)
class SkillRow:
    """One skill's row. What only admins read is empty for a member."""

    SUMMARY_MAX: ClassVar[int] = 160
    # A full stop in "e.g. GitHub", "vs. main" or "U.S. English" ends no sentence.
    SENTENCE_END: ClassVar[re.Pattern[str]] = re.compile(
        r"(?<!\be\.g)(?<!\bi\.e)(?<!\bvs)(?<!\bcf)(?<!\b[A-Z]\.[A-Z])[.!?][\"'”’)\]]*(?=\s+[^\sa-z])"
    )

    skill: CatalogSkill
    owner: User | None = None
    """Whose it is, when personal."""
    is_own: bool = False
    problem: LoadProblem | None = None
    replaces: SafeString | str = ""
    model: str = ""
    uses: str = ""
    dialogs: SkillDialogs | None = None
    """For whoever may replace, download or delete it."""
    switch: SkillSwitch | None = None
    is_always_on: bool = False
    """Whether to tell an admin why there is no switch."""

    @property
    def is_editable(self) -> bool:
        return self.dialogs is not None

    @property
    def state(self) -> SkillState:
        return SkillState.of(self.skill)

    @property
    def is_muted(self) -> bool:
        return self.state == SkillState.DISABLED

    @property
    def owner_value(self) -> str:
        """What the Owner filter calls whose it is."""
        if self.is_own:
            return "me"
        return "everyone" if self.skill.origin == SkillOrigin.UPLOADED else str(self.skill.owner_id or "builtin")

    def mentions(self, text: str) -> bool:
        """Whether its name, summary or description holds ``text``, whatever the case."""
        fields = (self.skill.name, self.skill.summary, self.skill.description)
        return any(text.casefold() in field.casefold() for field in fields)

    @property
    def is_builtin(self) -> bool:
        return self.skill.origin == SkillOrigin.BUILTIN

    @property
    def url(self) -> str:
        return reverse("skills:detail", kwargs=self.skill.address)

    @property
    def text(self) -> str:
        """What the skill does, in one sentence."""
        if self.skill.summary:
            return Truncator(self.skill.summary).chars(self.SUMMARY_MAX)
        description = " ".join(self.skill.description.split())
        end = self.SENTENCE_END.search(description)
        return description[: end.end()] if end else description


class SkillList:
    """The rows ``viewer`` sees: their own skills, then the others, each by name, an uploaded skill before the built-in
    one of its name.

    Args:
        viewer: Who opens the list.
        params: The address's parameters, which narrow ``rows``.
    """

    def __init__(self, viewer: User, params: Mapping[str, Any] | None = None) -> None:
        self._viewer = viewer
        self._catalog = SkillCatalog.for_page(viewer)
        self.filter = SkillFilter(params or {}, owners=self.owners)

    @cached_property
    def rows(self) -> tuple[SkillRow, ...]:
        """Those that match the filters."""
        text, state, owner = (self.filter.cleaned(name) for name in SkillFilter.PARAMS)
        return tuple(
            row
            for row in self._all_rows
            if row.mentions(text) and state in ("", row.state) and owner in ("", row.owner_value)
        )

    @property
    def total(self) -> int:
        return len(self._all_rows)

    @cached_property
    def counts(self) -> list[tuple[SkillState, int]]:
        """How many ``rows`` are in each state that has any."""
        counts = Counter(row.state for row in self.rows)
        return [(state, counts[state]) for state in SkillState if counts[state]]

    def named(self, name: str) -> list[SkillRow]:
        """Every row of ``name``, whatever the filters."""
        return [row for row in self._all_rows if row.skill.name == name]

    @cached_property
    def owners(self) -> list[tuple[str, str]]:
        """What the Owner filter offers: an admin may pick each member with a skill, too."""
        owners = [
            ("me", gettext("You")),
            ("everyone", gettext("Everyone")),
            ("builtin", pgettext("skill owner", "Built in")),
        ]
        members = ((str(pk), user.name or user.email) for pk, user in self._owners.items() if pk != self._viewer.pk)
        return [*owners, *sorted(members, key=lambda member: member[1].casefold())]

    @property
    def has_member_owners(self) -> bool:
        return len(self._owners) > 1

    @cached_property
    def _all_rows(self) -> tuple[SkillRow, ...]:
        skills = sorted(self._catalog.with_page, key=lambda skill: not self._is_own(skill))
        if not self._viewer.is_admin:
            return tuple(self._row(skill) for skill in skills)
        uses = SkillInvocation.recent().counts(skills)
        site = site_settings.snapshot()
        return tuple(
            self._row(
                skill,
                replaces=self._replaces(skill),
                model=self._model(skill, site),
                uses=self._uses_label(uses.get(skill.skill_id or skill.name, 0)),
            )
            for skill in skills
        )

    @cached_property
    def _own_count(self) -> int:
        return sum(self._is_own(skill) for skill in self._catalog.entries)

    @property
    def has_own(self) -> bool:
        return self._own_count > 0

    @property
    def is_full(self) -> bool:
        """Whether ``viewer`` has as many skills as one person can have."""
        return self._own_count >= MAX_PERSONAL_SKILLS

    @property
    def has_editable(self) -> bool:
        return any(row.is_editable for row in self._all_rows)

    def _row(self, skill: CatalogSkill, **for_admins: Any) -> SkillRow:
        is_editable = skill.skill_id is not None and skill.is_owned_by(self._viewer)
        return SkillRow(
            skill,
            owner=None if skill.owner_id is None else self._owners[skill.owner_id],
            is_own=self._is_own(skill),
            problem=LoadProblem.of(skill, self._catalog),
            dialogs=SkillDialogs(skill, self._catalog) if is_editable else None,
            switch=None if skill.is_shadowed else SkillSwitch.of(skill, self._catalog, self._viewer),
            is_always_on=skill.is_always_on and self._viewer.is_admin and not skill.is_shadowed,
            **for_admins,
        )

    def _is_own(self, skill: CatalogSkill) -> bool:
        return skill.owner_id == self._viewer.pk

    @cached_property
    def _owners(self) -> Mapping[int, User]:
        others = {skill.owner_id for skill in self._catalog.entries} - {None, self._viewer.pk}
        return {self._viewer.pk: self._viewer} | (User.objects.in_bulk(others) if others else {})

    @staticmethod
    def _model(skill: CatalogSkill, site: SiteSnapshot) -> str:
        """The model someone set for ``skill``. The site's entries go by name, so none is a personal skill's."""
        if skill.is_personal:
            return ""
        return short_model_name(site_model_entries(skill.name, site)[0].model)

    def _replaces(self, skill: CatalogSkill) -> SafeString | str:
        """What ``skill`` loads in place of."""
        replaced = self._catalog.replaced_by(skill)
        if replaced is None:
            return ""
        if replaced.origin == SkillOrigin.MOUNTED:
            text = gettext("Replaces the {name} installed on the server.")
        else:
            text = gettext("Replaces DAIV’s built-in {name}.")
        return SkillWording.with_name(skill.name, text)

    @staticmethod
    def _uses_label(count: int) -> str:
        if not count:
            return gettext("Not used in 30 days")
        text = ngettext("%(count)s use in 30 days", "%(count)s uses in 30 days", count)
        return text % {"count": number_format(count)}
