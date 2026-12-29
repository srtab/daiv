"""The skill page: a skill's header and its row of tabs.

The SKILL.md and Files tabs are this app's views. The Models tab belongs to ``configuration`` and the Usage tab to
``dashboard``, because they read what this app may not import; all four build on ``SkillPageMixin`` and render a
template that extends ``skills/skill_page.html``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from core.mixins import BreadcrumbMixin
from core.model_choice import EMPTY_CHOICE
from skills.catalog import SkillCatalog
from skills.files import SKILL_MD, SkillContent, SkillDocument, SkillFilesError
from skills.load_problems import LoadProblem
from skills.models import Skill, SkillInvocation
from skills.services import site_model_entries

if TYPE_CHECKING:
    from django.http import HttpRequest
    from django.http.response import HttpResponseBase

    from accounts.models import User
    from core.model_choice import ModelChoice
    from skills.catalog import CatalogSkill

logger = logging.getLogger("daiv.skills")

SKILL_TABS = (
    ("instructions", _("SKILL.md"), "skills:detail"),
    ("files", _("Files"), "skills:files"),
    ("models", _("Models"), "skills:models"),
    ("usage", _("Usage"), "skills:usage"),
)
ADMIN_TABS = frozenset({"models", "usage"})


@dataclass(frozen=True)
class SkillPage:
    """One skill as its page shows it: an uploaded one, found by its row, or a built-in one, by its name.

    A skill that doesn't load keeps its page; ``problem`` says why. An uploaded one keeps it without its files too.
    """

    skill: CatalogSkill
    content: SkillContent
    viewer: User
    catalog: SkillCatalog
    upload: Skill | None = None

    @classmethod
    def of(cls, viewer: User, *, pk: int | None = None, name: str | None = None) -> SkillPage:
        """The page of upload ``pk``, or of built-in ``name``; ``Http404`` when ``viewer`` may see no such skill or its
        files can't be read."""
        upload = None if pk is None else Skill.objects.visible_get(viewer, pk)
        catalog = SkillCatalog.for_page(viewer, name=name if upload is None else upload.name)
        address = {"name": name} if pk is None else {"pk": pk}
        skill = next((skill for skill in catalog.with_page if skill.address == address), None)
        if skill is None:
            raise Http404("skill not found")
        try:
            content = skill.source.read() if skill.has_files else SkillContent({})
        except SkillFilesError as err:
            logger.exception("The files of skill %r can't be read for its page", skill.name)
            raise Http404("skill files unreadable") from err
        return cls(skill, content, viewer, catalog, upload)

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
    def text(self) -> str:
        """What the skill does: its summary, else its description."""
        return self.skill.summary or self.skill.description

    @property
    def has_files(self) -> bool:
        return self.skill.has_files

    @cached_property
    def document(self) -> SkillDocument:
        skill_md = self.content.files.get(SKILL_MD)
        return SkillDocument(skill_md.content.decode("utf-8", errors="replace") if skill_md else "", name=self.name)

    @property
    def body(self) -> str:
        return self.document.body

    @cached_property
    def declared_choice(self) -> ModelChoice:
        """The model and thinking level SKILL.md declares under ``metadata``, as the agent reads them."""
        return self.document.declared_choice if self.has_files else EMPTY_CHOICE

    @cached_property
    def files(self) -> list[dict[str, object]]:
        """The skill's files, relative to its folder."""
        return [{"path": path, "size": len(file.content)} for path, file in sorted(self.content.files.items())]

    def model_entry_count(self) -> int:
        """How many of the skill's model entries are set: its own, and those of the subagents it ships."""
        choice, subagents = site_model_entries(self.name)
        return bool(choice) + subagents


class SkillPageMixin(LoginRequiredMixin, BreadcrumbMixin):
    """A skill page's tab view: ``skill_page`` from the URL's ``pk`` or ``name``, and the header and tabs in its
    context. A member gets neither the admins' tabs nor the use count.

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
        """The Models tab saves by name, so a personal skill has none."""
        return frozenset({"models"}) if page.is_personal else frozenset()

    @property
    def viewer(self) -> User:
        return cast("User", self.request.user)

    @cached_property
    def skill_page(self) -> SkillPage:
        return SkillPage.of(self.viewer, **self.kwargs)

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = {**super().get_context_data(**kwargs), "skill": self.skill_page, "skill_tabs": self._tabs()}
        if self.viewer.is_admin:
            context["invocations_total"] = SkillInvocation.objects.of(self.skill_page.skill).count()
        return context

    def _tabs(self) -> list[dict[str, Any]]:
        page = self.skill_page
        counts = {"files": len(page.files)}
        hidden = self._missing_tabs(page) | (set() if page.has_files else {"files"})
        if self.viewer.is_admin:
            counts["models"] = page.model_entry_count()
        else:
            hidden |= ADMIN_TABS
        return [
            {
                "label": label,
                "url": reverse(url_name, kwargs=page.skill.address),
                "count": counts.get(key),
                "current": key == self.skill_tab,
            }
            for key, label, url_name in SKILL_TABS
            if key not in hidden
        ]

    def get_breadcrumbs(self):
        return [{"label": _("Skills"), "url": reverse("skills:list")}, {"label": self.skill_page.name, "url": None}]
