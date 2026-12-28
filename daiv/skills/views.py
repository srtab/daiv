from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.contrib import messages
from django.db.models import Count
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import TemplateView

from core.mixins import AdminRequiredMixin
from core.models import THINKING_OFF, THINKING_OFF_LABEL, ThinkingLevelChoices
from core.site_settings import site_settings
from core.utils import short_model_name
from skills.forms import SkillUploadForm
from skills.models import Skill, SkillInvocation
from skills.pages import SkillPageMixin
from skills.services import SkillChangedError, SkillService, list_builtins, site_model_entries
from skills.storage import SkillArchive

if TYPE_CHECKING:
    from core.model_choice import ModelChoice

logger = logging.getLogger("daiv.skills")


def _choice_label(choice: ModelChoice) -> str:
    """``"Sonnet 5.5 · High"``, or the model or level alone; empty when ``choice`` is unset."""
    level = choice.thinking_level
    level_label = THINKING_OFF_LABEL if level == THINKING_OFF else (ThinkingLevelChoices(level).label if level else "")
    return " · ".join(str(part) for part in (short_model_name(choice.model), level_label) if part)


class SkillListView(AdminRequiredMixin, TemplateView):
    template_name = "skills/list.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        custom_skills = list(Skill.objects.shared().select_related("uploaded_by"))
        # list_builtins() returns an lru_cached list of shared dicts; shallow-copy
        # each entry before annotating so we don't mutate cached state.
        builtin_skills = [dict(entry) for entry in list_builtins()]

        counts = {
            (row["name"], row["source"]): row["c"]
            for row in (SkillInvocation.objects.values("name", "source").annotate(c=Count("id")))
        }

        snapshot = site_settings.snapshot()
        custom_names = {skill.name for skill in custom_skills}
        builtin_names = {entry["name"] for entry in builtin_skills}
        for skill in custom_skills:
            skill.invocations_count = counts.get((skill.name, SkillInvocation.Source.GLOBAL), 0)
            skill.overrides_builtin = skill.name in builtin_names
            choice, skill.subagent_models = site_model_entries(skill.name, snapshot)
            skill.model = _choice_label(choice)
        # A custom upload shadows the built-in of the same name; drop the
        # shadowed entry so the list shows only the active skill.
        builtin_skills = [entry for entry in builtin_skills if entry["name"] not in custom_names]
        for entry in builtin_skills:
            entry["invocations_count"] = counts.get((entry["name"], SkillInvocation.Source.BUILTIN), 0)
            choice, entry["subagent_models"] = site_model_entries(entry["name"], snapshot)  # ty: ignore[invalid-assignment]
            entry["model"] = _choice_label(choice)

        ctx["custom_skills"] = custom_skills
        ctx["builtin_skills"] = builtin_skills
        return ctx


class SkillUploadView(AdminRequiredMixin, View):
    http_method_names = ["get", "post"]
    template_name = "skills/skill_upload.html"

    @staticmethod
    def _breadcrumbs():
        return [{"label": _("Skills"), "url": reverse("skills:list")}, {"label": _("Upload skill"), "url": None}]

    def _render(self, request, form, *, package=None, existing=None, conflict=False, status=200):
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "package": package,
                "existing": existing,
                "conflict": conflict,
                "breadcrumbs": self._breadcrumbs(),
            },
            status=status,
        )

    @staticmethod
    def _existing(name: str) -> Skill | None:
        return Skill.objects.shared().select_related("uploaded_by").filter(name=name).first()

    def get(self, request):
        return self._render(request, SkillUploadForm())

    def post(self, request):
        form = SkillUploadForm(request.POST, request.FILES)
        if not form.is_valid():
            return self._render(request, form)

        package = form.cleaned_data["package"]
        force = bool(form.cleaned_data.get("force"))
        existing = self._existing(package.name)
        if existing is not None and not force:
            return self._render(request, form, package=package, existing=existing, conflict=True)

        try:
            SkillService(request.user).upload(package, replaces=existing.version if existing is not None else None)
        except SkillChangedError:
            existing = self._existing(package.name)
            changed = _(
                "Someone changed %(name)s while you were here. Check what this upload replaces, then upload again."
            )
            form.add_error("zip", changed % {"name": package.name})
            return self._render(request, form, package=package, existing=existing, conflict=existing is not None)
        except OSError:
            logger.exception("Could not save skill %r", package.name)
            form.add_error("zip", _("Could not save the skill. Please try again."))
            return self._render(request, form, package=package, existing=existing, conflict=existing is not None)

        messages.success(request, _("Skill '%(name)s' uploaded.") % {"name": package.name})
        return redirect("skills:list")


class SkillDetailView(AdminRequiredMixin, SkillPageMixin, TemplateView):
    """The skill page's SKILL.md tab."""

    template_name = "skills/skill_md.html"
    skill_tab = "instructions"


class SkillFilesView(AdminRequiredMixin, SkillPageMixin, TemplateView):
    """The skill page's Files tab."""

    template_name = "skills/skill_files.html"
    skill_tab = "files"


class SkillDeleteView(AdminRequiredMixin, View):
    http_method_names = ["get", "post"]
    template_name = "skills/skill_confirm_delete.html"

    @staticmethod
    def _breadcrumbs(skill):
        return [
            {"label": _("Skills"), "url": reverse("skills:list")},
            {"label": skill.name, "url": reverse("skills:detail", args=[skill.name])},
            {"label": _("Delete"), "url": None},
        ]

    def get(self, request, name):
        skill = get_object_or_404(Skill.objects.shared(), name=name)
        return render(request, self.template_name, {"object": skill, "breadcrumbs": self._breadcrumbs(skill)})

    def post(self, request, name):
        skill = get_object_or_404(Skill.objects.shared(), name=name)
        SkillService(request.user).delete(skill)
        messages.success(request, _("Skill '%(name)s' deleted.") % {"name": skill.name})
        return redirect("skills:list")


class SkillZipDownloadView(AdminRequiredMixin, View):
    http_method_names = ["get"]

    def get(self, request, name):
        skill = get_object_or_404(Skill.objects.shared(), name=name)
        if SkillArchive.is_missing(skill.archive_digest):
            raise Http404("the skill's ZIP is missing")
        return FileResponse(
            SkillArchive.open(skill.archive_digest),
            as_attachment=True,
            filename=f"{skill.name}.zip",
            content_type="application/zip",
        )
