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

from django.http import Http404
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from core.mixins import BreadcrumbMixin
from core.model_choice import EMPTY_CHOICE
from skills.catalog import SkillCatalog, SkillOrigin
from skills.files import SKILL_MD, SkillContent, SkillDocument, SkillFilesError
from skills.models import Skill, SkillInvocation
from skills.services import site_model_entries

if TYPE_CHECKING:
    from django.http import HttpRequest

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


@dataclass(frozen=True)
class SkillPage:
    """The skill the agent invokes as ``name``: the uploaded one, else the built-in skill it would replace.

    An uploaded one keeps its page without its files; ``replacement`` is then what runs load instead, if anything.
    """

    name: str
    description: str
    source: SkillInvocation.Source
    content: SkillContent
    upload: Skill | None = None
    has_files: bool = True
    replacement: CatalogSkill | None = None

    @classmethod
    def of(cls, name: str, viewer: User) -> SkillPage:
        """``name``'s page for ``viewer``; ``Http404`` when no such skill exists or its files can't be read."""
        catalog = SkillCatalog.for_page(viewer)
        origins = (SkillOrigin.UPLOADED, SkillOrigin.BUILTIN)
        skill = next((s for s in catalog.entries if s.name == name and s.origin in origins), None)
        if skill is None:
            raise Http404("skill not found")
        upload = Skill.objects.shared().select_related("uploaded_by").filter(pk=skill.skill_id).first()
        try:
            content = skill.source.read() if skill.has_files else SkillContent({})
        except SkillFilesError as err:
            logger.exception("The files of skill %r can't be read for its page", name)
            raise Http404("skill files unreadable") from err
        return cls(
            name=name,
            description=skill.description,
            source=SkillInvocation.Source(skill.origin.value),
            content=content,
            upload=upload,
            has_files=skill.has_files,
            replacement=None if skill.has_files else catalog.loading.get(name),
        )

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

    @property
    def runs_builtin_instead(self) -> bool:
        return self.replacement is not None and self.replacement.origin == SkillOrigin.BUILTIN

    def model_entry_count(self) -> int:
        """How many of the skill's model entries are set: its own, and those of the subagents it ships."""
        choice, subagents = site_model_entries(self.name)
        return bool(choice) + subagents


class SkillPageMixin(BreadcrumbMixin):
    """A skill page's tab view: ``skill_page`` from the URL's ``name``, and the header and tabs in its context."""

    skill_tab: ClassVar[str]
    kwargs: dict[str, Any]
    request: HttpRequest

    @cached_property
    def skill_page(self) -> SkillPage:
        return SkillPage.of(self.kwargs["name"], cast("User", self.request.user))

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        page = self.skill_page
        counts = {"files": len(page.files), "models": page.model_entry_count()}
        return {
            **super().get_context_data(**kwargs),
            "skill": page,
            "invocations_total": SkillInvocation.objects.filter(name=page.name, source=page.source).count(),
            "skill_tabs": [
                {
                    "label": label,
                    "url": reverse(url_name, args=[page.name]),
                    "count": counts.get(key),
                    "current": key == self.skill_tab,
                }
                for key, label, url_name in SKILL_TABS
                if page.has_files or key != "files"
            ],
        }

    def get_breadcrumbs(self):
        return [{"label": _("Skills"), "url": reverse("skills:list")}, {"label": self.skill_page.name, "url": None}]
