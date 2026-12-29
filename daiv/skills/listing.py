"""The Skills page's list."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, ClassVar

from django.db.models import Count
from django.urls import reverse
from django.utils.formats import number_format
from django.utils.html import format_html
from django.utils.text import Truncator
from django.utils.translation import gettext, ngettext

from core.site_settings import site_settings
from core.utils import short_model_name
from skills.catalog import SkillCatalog, SkillOrigin
from skills.load_problems import LoadProblem
from skills.models import SkillInvocation
from skills.services import site_model_entries

if TYPE_CHECKING:
    from collections.abc import Mapping

    from django.utils.safestring import SafeString

    from accounts.models import User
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
    problem: LoadProblem | None = None
    replaces: SafeString | str = ""
    model: str = ""
    uses: str = ""
    is_editable: bool = False
    """Whether the viewer may replace, download or delete it."""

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
    """The rows ``viewer`` sees, by name, an uploaded skill before the built-in one of its name."""

    def __init__(self, viewer: User) -> None:
        self._is_admin = viewer.is_admin
        self._catalog = SkillCatalog.for_page(viewer)

    @cached_property
    def rows(self) -> tuple[SkillRow, ...]:
        if not self._is_admin:
            return tuple(SkillRow(skill, self._problem(skill)) for skill in self._catalog.with_page)
        uses = self._uses()
        site = site_settings.snapshot()
        return tuple(
            SkillRow(
                skill,
                self._problem(skill),
                replaces=self._replaces(skill),
                model=short_model_name(site_model_entries(skill.name, site)[0].model),
                uses=self._uses_label(uses.get((skill.name, skill.origin.value), 0)),
                is_editable=skill.skill_id is not None,
            )
            for skill in self._catalog.with_page
        )

    @property
    def shadowed(self) -> int:
        return sum(1 for row in self.rows if row.problem is not None and row.problem.is_shadowed)

    def _problem(self, skill: CatalogSkill) -> LoadProblem | None:
        return LoadProblem.of(skill, self._catalog)

    def _replaces(self, skill: CatalogSkill) -> SafeString | str:
        """What ``skill`` loads in place of."""
        if skill.origin != SkillOrigin.UPLOADED or not skill.loads:
            return ""
        replaced = self._catalog.without_upload(skill.name)
        if replaced is None:
            return ""
        if replaced.origin == SkillOrigin.MOUNTED:
            text = gettext("Replaces the {name} installed on the server.")
        else:
            text = gettext("Replaces DAIV’s built-in {name}.")
        return format_html(text, name=format_html("<code>{}</code>", skill.name))

    def _uses(self) -> Mapping[tuple[str, str], int]:
        """How often each listed skill ran over the days the Usage tab charts, by name and source."""
        skills = self._catalog.with_page
        rows = (
            SkillInvocation
            .recent()
            .filter(name__in={skill.name for skill in skills}, source__in={skill.origin.value for skill in skills})
            .values_list("name", "source")
            .annotate(count=Count("id"))
        )
        return {(name, source): count for name, source, count in rows}

    @staticmethod
    def _uses_label(count: int) -> str:
        if not count:
            return gettext("Not used in 30 days")
        text = ngettext("%(count)s use in 30 days", "%(count)s uses in 30 days", count)
        return text % {"count": number_format(count)}
