from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import DatabaseError
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import ListView, TemplateView

from core.mixins import BreadcrumbMixin
from skills.catalog import SkillCatalog
from skills.constants import MAX_ZIP_BYTES
from skills.forms import SkillUploadForm
from skills.listing import SkillList
from skills.models import Skill, SkillScope
from skills.pages import SkillPageMixin
from skills.services import SkillChangedError, SkillLimitError, SkillService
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
        return super().get_context_data(total=len(self.skills.rows), skills=self.skills, **kwargs)


class SkillUploadView(LoginRequiredMixin, BreadcrumbMixin, TemplateView):
    """The upload form. Its script posts the ZIP it checked, and shows the answer or opens the stored skill's page.

    ``?scope=`` is whom the skill it opens for is for; only an admin may choose another.
    """

    template_name = "skills/skill_upload.html"
    extra_context = {"max_zip_bytes": MAX_ZIP_BYTES}

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        asked = SkillUploadForm.scope_of(self.request.GET.get("scope"))
        scopes = SkillService(self.request.user).scopes  # ty: ignore[invalid-argument-type]
        return super().get_context_data(scope=asked if asked in scopes else SkillScope.USER, **kwargs)

    def get_breadcrumbs(self):
        return [{"label": _("Skills"), "url": reverse("skills:list")}, {"label": _("Upload skill"), "url": None}]

    def post(self, request: HttpRequest) -> JsonResponse:
        service = SkillService(request.user)  # ty: ignore[invalid-argument-type]
        form = SkillUploadForm(request.POST, request.FILES)
        service.require_scope(form.scope)
        if not form.is_valid():
            return JsonResponse(UploadAnswer(request.user, form).as_dict())  # ty: ignore[invalid-argument-type]
        package = form.cleaned_data["zip"]
        try:
            skill = service.upload(package, scope=form.scope, replaces=form.version)
        except SkillLimitError:
            return JsonResponse(UploadAnswer(request.user, form).as_dict())  # ty: ignore[invalid-argument-type]
        except SkillChangedError:
            return JsonResponse(UploadAnswer(request.user, form, failure=UploadAnswer.changed(package.name)).as_dict())  # ty: ignore[invalid-argument-type]
        except OSError, DatabaseError:
            logger.exception("Could not save skill %r", package.name)
            return JsonResponse(UploadAnswer(request.user, form, failure=UploadAnswer.not_saved()).as_dict())  # ty: ignore[invalid-argument-type]
        messages.success(request, self._stored_message(skill))
        return JsonResponse({"url": reverse("skills:detail", kwargs={"pk": skill.pk})})

    def _stored_message(self, skill: Skill) -> str:
        is_taken = skill.scope == SkillScope.USER and SkillCatalog.for_user(None).holder(skill.name)
        if is_taken:
            return _("Uploaded %(name)s. It doesn’t load, because its name is taken.") % {"name": skill.name}
        return _("Uploaded %(name)s. Runs that start from now on load it.") % {"name": skill.name}


class SkillUploadCheckView(LoginRequiredMixin, View):
    """Says what an upload of the chosen ZIP would do, and stores nothing."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest) -> JsonResponse:
        form = SkillUploadForm(request.POST, request.FILES)
        SkillService(request.user).require_scope(form.scope)  # ty: ignore[invalid-argument-type]
        return JsonResponse(UploadAnswer(request.user, form).as_dict())  # ty: ignore[invalid-argument-type]


class SkillDetailView(SkillPageMixin, TemplateView):
    """The skill page's SKILL.md tab."""

    template_name = "skills/skill_md.html"
    skill_tab = "instructions"


class SkillFilesView(SkillPageMixin, TemplateView):
    """The skill page's Files tab."""

    template_name = "skills/skill_files.html"
    skill_tab = "files"


class OldSkillAddressView(LoginRequiredMixin, View):
    """A skill's address from when it held only the name: leads to the uploaded skill of that name, else the built-in
    one."""

    http_method_names = ["get", "head"]
    tab = "detail"

    def get(self, request: HttpRequest, name: str) -> HttpResponse:
        shared = SkillCatalog.for_user(None).with_page
        skill = next((skill for skill in shared if skill.name == name), None)
        if skill is None:
            raise Http404("skill not found")
        return redirect(f"skills:{self.tab}", **skill.address)  # ty: ignore[no-matching-overload]


class SkillDeleteView(LoginRequiredMixin, View):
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
        skill = Skill.objects.owned_get(request.user, pk)
        return render(request, self.template_name, {"object": skill, "breadcrumbs": self._breadcrumbs(skill)})

    def post(self, request, pk):
        skill = Skill.objects.visible_get(request.user, pk)
        SkillService(request.user).delete(skill)
        messages.success(request, _("Deleted %(name)s.") % {"name": skill.name})
        return redirect("skills:list")


class SkillZipDownloadView(LoginRequiredMixin, View):
    http_method_names = ["get"]

    def get(self, request, pk):
        skill = Skill.objects.owned_get(request.user, pk)
        if SkillArchive.is_missing(skill.archive_digest):
            raise Http404("the skill's ZIP is missing")
        return FileResponse(
            SkillArchive.open(skill.archive_digest),
            as_attachment=True,
            filename=f"{skill.name}.zip",
            content_type="application/zip",
        )
