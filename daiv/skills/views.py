from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import DatabaseError
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import ListView, TemplateView

from core.mixins import AdminRequiredMixin, BreadcrumbMixin
from skills.catalog import SkillCatalog
from skills.constants import MAX_ZIP_BYTES
from skills.forms import SkillUploadForm
from skills.listing import SkillList
from skills.models import Skill
from skills.pages import SkillPageMixin
from skills.services import SkillChangedError, SkillService
from skills.storage import SkillArchive
from skills.uploads import UploadAnswer

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

logger = logging.getLogger("daiv.skills")


class SkillListView(LoginRequiredMixin, ListView):
    template_name = "skills/list.html"
    context_object_name = "rows"
    paginate_by = 20

    @cached_property
    def skills(self) -> SkillList:
        return SkillList(self.request.user)  # ty: ignore[invalid-argument-type]

    def get_queryset(self):
        return self.skills.rows

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        return super().get_context_data(total=len(self.skills.rows), shadowed=self.skills.shadowed, **kwargs)


class SkillUploadView(AdminRequiredMixin, BreadcrumbMixin, TemplateView):
    """The upload form. Its script posts the ZIP it checked, and shows the answer or opens the stored skill's page."""

    template_name = "skills/skill_upload.html"
    extra_context = {"max_zip_bytes": MAX_ZIP_BYTES}

    def get_breadcrumbs(self):
        return [{"label": _("Skills"), "url": reverse("skills:list")}, {"label": _("Upload skill"), "url": None}]

    def post(self, request: HttpRequest) -> JsonResponse:
        form = SkillUploadForm(request.POST, request.FILES)
        if not form.is_valid():
            return JsonResponse(UploadAnswer(request.user, form).as_dict())  # ty: ignore[invalid-argument-type]
        package = form.cleaned_data["zip"]
        try:
            skill = SkillService(request.user).upload(package, replaces=form.version)  # ty: ignore[invalid-argument-type]
        except SkillChangedError:
            return JsonResponse(UploadAnswer(request.user, form, failure=UploadAnswer.changed(package.name)).as_dict())  # ty: ignore[invalid-argument-type]
        except OSError, DatabaseError:
            logger.exception("Could not save skill %r", package.name)
            return JsonResponse(UploadAnswer(request.user, form, failure=UploadAnswer.not_saved()).as_dict())  # ty: ignore[invalid-argument-type]
        messages.success(request, _("Uploaded %(name)s. Runs that start from now on load it.") % {"name": package.name})
        return JsonResponse({"url": reverse("skills:detail", kwargs={"pk": skill.pk})})


class SkillUploadCheckView(AdminRequiredMixin, View):
    """Says what an upload of the chosen ZIP would do, and stores nothing."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest) -> JsonResponse:
        return JsonResponse(UploadAnswer(request.user, SkillUploadForm(request.POST, request.FILES)).as_dict())  # ty: ignore[invalid-argument-type]


class SkillDetailView(LoginRequiredMixin, SkillPageMixin, TemplateView):
    """The skill page's SKILL.md tab."""

    template_name = "skills/skill_md.html"
    skill_tab = "instructions"


class SkillFilesView(LoginRequiredMixin, SkillPageMixin, TemplateView):
    """The skill page's Files tab."""

    template_name = "skills/skill_files.html"
    skill_tab = "files"


class OldSkillAddressView(LoginRequiredMixin, View):
    """A skill's address from when it held only the name: leads to the uploaded skill of that name, else the built-in
    one."""

    http_method_names = ["get", "head"]
    tab = "detail"

    def get(self, request: HttpRequest, name: str) -> HttpResponse:
        skills = SkillCatalog.for_page(request.user).with_page  # ty: ignore[invalid-argument-type]
        skill = next((skill for skill in skills if skill.name == name), None)
        if skill is None:
            raise Http404("skill not found")
        return redirect(f"skills:{self.tab}", **skill.address)  # ty: ignore[no-matching-overload]


class SkillDeleteView(AdminRequiredMixin, View):
    http_method_names = ["get", "post"]
    template_name = "skills/skill_confirm_delete.html"

    @staticmethod
    def _breadcrumbs(skill):
        return [
            {"label": _("Skills"), "url": reverse("skills:list")},
            {"label": skill.name, "url": reverse("skills:detail", kwargs={"pk": skill.pk})},
            {"label": _("Delete"), "url": None},
        ]

    def get(self, request, pk):
        skill = get_object_or_404(Skill.objects.shared(), pk=pk)
        return render(request, self.template_name, {"object": skill, "breadcrumbs": self._breadcrumbs(skill)})

    def post(self, request, pk):
        skill = get_object_or_404(Skill.objects.shared(), pk=pk)
        SkillService(request.user).delete(skill)
        messages.success(request, _("Deleted %(name)s.") % {"name": skill.name})
        return redirect("skills:list")


class SkillZipDownloadView(AdminRequiredMixin, View):
    http_method_names = ["get"]

    def get(self, request, pk):
        skill = get_object_or_404(Skill.objects.shared(), pk=pk)
        if SkillArchive.is_missing(skill.archive_digest):
            raise Http404("the skill's ZIP is missing")
        return FileResponse(
            SkillArchive.open(skill.archive_digest),
            as_attachment=True,
            filename=f"{skill.name}.zip",
            content_type="application/zip",
        )
