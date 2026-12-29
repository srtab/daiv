"""The skill page: a skill's header, its facts and files, and the admins' row of tabs.

No tab's view is here, because each reads what this app may not import: the Overview and Usage tabs belong to
``dashboard`` and the Models tab to ``configuration``. All three build on ``SkillPageMixin`` and render a template that
extends ``skills/skill_page.html``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.urls import NoReverseMatch, reverse
from django.utils.formats import date_format, number_format
from django.utils.http import urlencode
from django.utils.timezone import localtime
from django.utils.translation import gettext, ngettext, pgettext
from django.utils.translation import gettext_lazy as _

from core.file_viewer import FileSet, UnreadableFilesError
from core.mixins import BreadcrumbMixin
from core.model_choice import EMPTY_CHOICE
from skills.catalog import SkillCatalog
from skills.controls import SkillDialogs, SkillSwitch
from skills.files import SKILL_MD, SkillFilesError
from skills.filters import SkillState
from skills.load_problems import DisabledByAdmin, LoadProblem
from skills.models import Skill, SkillInvocation
from skills.services import skill_subagents

if TYPE_CHECKING:
    from collections.abc import Mapping

    from django.http import HttpRequest
    from django.http.response import HttpResponseBase

    from accounts.models import User
    from core.model_choice import ModelChoice
    from skills.catalog import CatalogSkill

SKILL_TABS = (
    ("overview", _("Overview"), "skills:detail", "document-text"),
    ("models", _("Models"), "skills:models", "cpu-chip"),
    ("usage", _("Usage"), "skills:usage", "chart-bar"),
)
ADMIN_TABS = frozenset({"models", "usage"})

PHRASE_LENGTHS = range(2, 121)
# Of any length: a quote the pattern passed over would pair its closing mark with the next one's opening mark.
DOUBLE_QUOTED = re.compile(r"[\"“]([^\"“”]*)[\"”]")
# A quote with a letter on its outer side is an apostrophe.
SINGLE_QUOTED = re.compile(r"(?<!\w)['‘](?=\S)(.+?)['’](?!\w)")


class SkillFiles(FileSet):
    """The files of ``skill``, for its page."""

    MAIN_FILE = SKILL_MD

    def __init__(self, skill: CatalogSkill) -> None:
        self._skill = skill

    @cached_property
    def sizes(self) -> Mapping[str, int]:
        try:
            return self._skill.source.sizes()
        except SkillFilesError as err:
            raise UnreadableFilesError(f"skill {self._skill.name!r}") from err

    def read(self, path: str) -> bytes:
        try:
            return self._skill.source.read_file(path)
        except SkillFilesError as err:
            raise UnreadableFilesError(f"skill {self._skill.name!r}, {path!r}") from err

    def page_url(self, path: str) -> str:
        page = reverse("skills:detail", kwargs=self._skill.address)
        return page if path == self.MAIN_FILE else f"{page}?{urlencode({'file': path})}"

    def raw_url(self, path: str) -> str | None:
        try:
            return reverse("skills:raw", kwargs={**self._skill.address, "path": path})
        except NoReverseMatch:
            # A file's name can hold a line break, which the URL's ``path`` doesn't match.
            return None


class SkillFacts:
    """The key facts of ``page``'s skill that this app can tell."""

    def __init__(self, page: SkillPage) -> None:
        self._page = page
        self._skill = page.skill

    @property
    def is_run_by_viewer(self) -> bool:
        """Whether typing its name runs this skill for the viewer, or would once they turn it on."""
        is_theirs = not self._skill.is_personal or self._skill.owner_id == self._page.viewer.pk
        is_ready = self._skill.has_files and not self._skill.is_shadowed
        return is_theirs and is_ready and (self._skill.loads or self._skill.is_owned_by(self._page.viewer))

    @property
    def loads_in(self) -> str:
        if not self._skill.loads:
            return pgettext("whose runs load it", "No runs")
        if not self._skill.is_personal:
            return gettext("Everyone’s runs")
        owner = self._page.other_owner
        return gettext("%(owner)s’s runs") % {"owner": owner} if owner else gettext("Your runs")

    @property
    def added_by(self) -> str:
        upload = self._page.upload
        if upload is None:
            return gettext("DAIV, built in")
        person = self._page.uploader
        if person is None:
            name = gettext("An admin")
        else:
            name = gettext("You") if person == self._page.viewer else person.name or person.email
        return gettext("%(person)s, %(date)s") % {
            "person": name,
            "date": date_format(localtime(upload.uploaded_at), "DATE_FORMAT"),
        }

    @cached_property
    def used(self) -> str:
        """How often the owner of a personal skill used it; empty for anyone else, and for an admin, who has the Usage
        tab."""
        if not self._skill.is_personal or self._page.other_owner or self._page.viewer.is_admin:
            return ""
        if count := SkillInvocation.recent().of(self._skill).count():
            text = ngettext("%(count)s time in 30 days", "%(count)s times in 30 days", count)
            return text % {"count": number_format(count)}
        has_uses = SkillInvocation.objects.of(self._skill).exists()
        return gettext("Not in 30 days") if has_uses else gettext("Never")


@dataclass(frozen=True)
class SkillPage:
    """One skill as its page shows it: an uploaded one, found by its row, or a built-in one, by its name.

    A skill that doesn't load keeps its page; ``problem`` says why. An uploaded one keeps it without its files too.
    """

    skill: CatalogSkill
    viewer: User
    catalog: SkillCatalog
    upload: Skill | None = None

    @classmethod
    def of(cls, viewer: User, *, pk: int | None = None, name: str | None = None) -> SkillPage:
        """The page of upload ``pk``, or of built-in ``name``; ``Http404`` when ``viewer`` may see no such skill."""
        upload = None if pk is None else Skill.objects.visible_get(viewer, pk)
        catalog = SkillCatalog.for_page(viewer, name=name if upload is None else upload.name)
        skill = catalog.at(pk=pk, name=name)
        if skill is None:
            raise Http404("skill not found")
        return cls(skill, viewer, catalog, upload)

    @property
    def name(self) -> str:
        return self.skill.name

    @property
    def is_personal(self) -> bool:
        return self.skill.is_personal

    @cached_property
    def problem(self) -> LoadProblem | None:
        return LoadProblem.of(self.skill, self.catalog, owner=self.other_owner)

    @property
    def disabled_by_admin(self) -> DisabledByAdmin | None:
        return DisabledByAdmin.of(self.skill, self.catalog, self.viewer)

    @property
    def is_always_on(self) -> bool:
        return self.skill.is_always_on and self.viewer.is_admin

    @property
    def state(self) -> SkillState:
        return SkillState.of(self.skill)

    @cached_property
    def switch(self) -> SkillSwitch | None:
        return SkillSwitch.of(self.skill, self.catalog, self.viewer)

    @cached_property
    def dialogs(self) -> SkillDialogs:
        return SkillDialogs(self.skill, self.catalog)

    @property
    def is_editable(self) -> bool:
        """Whether the viewer may replace, download or delete it."""
        return self.upload is not None and self.upload.is_owned_by(self.viewer)

    @property
    def other_owner(self) -> str:
        """The name of the person whose skill it is; empty when it is the viewer's own, or shared."""
        owner = self.upload.user if self.upload is not None else None
        return "" if owner is None or owner == self.viewer else owner.name or owner.email

    @property
    def uploader(self) -> User | None:
        """``None`` for a built-in skill, and once the admin's account is gone."""
        return None if self.upload is None else self.upload.user or self.upload.uploaded_by

    @property
    def has_files(self) -> bool:
        return self.skill.has_files

    @cached_property
    def files(self) -> SkillFiles:
        return SkillFiles(self.skill)

    @cached_property
    def facts(self) -> SkillFacts:
        return SkillFacts(self)

    @property
    def phrases(self) -> list[str]:
        """What a person can ask for it with: the phrases its description puts in quotes."""
        found = DOUBLE_QUOTED.findall(self.skill.description) or SINGLE_QUOTED.findall(self.skill.description)
        cleaned = (phrase.strip().rstrip(",. ") for phrase in found if len(phrase) in PHRASE_LENGTHS)
        return list(dict.fromkeys(phrase for phrase in cleaned if phrase))

    @property
    def has_models_tab(self) -> bool:
        """Whether it ships subagents, which go by name: a personal skill never does."""
        return not self.is_personal and bool(skill_subagents(self.name))

    @cached_property
    def declared_choice(self) -> ModelChoice:
        """The model and thinking level SKILL.md declares under ``metadata``, as the agent reads them."""
        return self.skill.declared_choice if self.has_files else EMPTY_CHOICE

    @cached_property
    def invocations_total(self) -> int:
        return SkillInvocation.objects.of(self.skill).count()


class SkillPageMixin(LoginRequiredMixin, BreadcrumbMixin):
    """A skill page's tab view: ``skill_page`` from the URL's ``pk`` or ``name``, and the header and tabs in its
    context. A member gets no tabs.

    Someone else's skill answers as not found at an admins' tab too, so a refusal never tells that it exists.
    """

    skill_tab: ClassVar[str]
    kwargs: dict[str, Any]
    request: HttpRequest

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if request.user.is_authenticated:
            self._check_tab()
        return super().dispatch(request, *args, **kwargs)

    def _check_tab(self) -> None:
        if self.skill_tab in self._missing_tabs(self.skill_page):
            raise Http404("the skill has no such tab")
        if self.skill_tab in ADMIN_TABS and not self.viewer.is_admin:
            raise PermissionDenied

    @staticmethod
    def _missing_tabs(page: SkillPage) -> frozenset[str]:
        return frozenset() if page.has_models_tab else frozenset({"models"})

    @property
    def viewer(self) -> User:
        return cast("User", self.request.user)

    @cached_property
    def skill_page(self) -> SkillPage:
        return SkillPage.of(self.viewer, **self.kwargs)

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        return {
            **super().get_context_data(**kwargs),
            "skill": self.skill_page,
            "skill_tabs": self._tabs(),
            "has_save_bar": self.skill_tab == "models",
        }

    def _tabs(self) -> list[dict[str, Any]]:
        if not self.viewer.is_admin:
            return []
        missing = self._missing_tabs(self.skill_page)
        return [
            {
                "label": label,
                "icon": icon,
                "url": reverse(url_name, kwargs=self.skill_page.skill.address),
                "current": key == self.skill_tab,
            }
            for key, label, url_name, icon in SKILL_TABS
            if key not in missing
        ]

    def get_breadcrumbs(self):
        return [{"label": _("Skills"), "url": reverse("skills:list")}, {"label": self.skill_page.name, "url": None}]
