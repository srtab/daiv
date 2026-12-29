from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import DatabaseError
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.decorators.vary import vary_on_headers
from django.views.generic import ListView, TemplateView

from core.file_viewer import UnreadableFilesError
from core.mixins import BreadcrumbMixin
from core.models import LoadStatus
from core.untrusted_files import InertFileResponse
from core.utils import is_htmx
from skills.catalog import SkillCatalog
from skills.constants import MAX_ZIP_BYTES
from skills.controls import SkillDialogs
from skills.filters import SkillFilter, SkillState
from skills.forms import SkillUploadForm
from skills.listing import SkillList
from skills.models import Skill, SkillScope
from skills.pages import SkillPage
from skills.services import AlwaysOnError, SkillChangedError, SkillLimitError, SkillService
from skills.storage import SkillArchive
from skills.uploads import UploadAnswer

if TYPE_CHECKING:
    from django.http import HttpRequest

    from core.file_viewer import FileSet

logger = logging.getLogger("daiv.skills")


@method_decorator(vary_on_headers("HX-Request"), name="dispatch")
class SkillListView(LoginRequiredMixin, ListView):
    context_object_name = "rows"
    paginate_by = 20

    def get_template_names(self) -> list[str]:
        return ["skills/_list_results.html" if is_htmx(self.request) else "skills/list.html"]

    @cached_property
    def skills(self) -> SkillList:
        return SkillList(self.request.user, self.request.GET)  # ty: ignore[invalid-argument-type]

    def get_queryset(self):
        return self.skills.rows

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        current = {f"current_{name}": self.skills.filter.cleaned(name) for name in SkillFilter.PARAMS}
        current["current_status"] = self.skills.filter.state  # ty: ignore[invalid-assignment]
        states = [(state, state.label) for state in SkillState]
        return super().get_context_data(skills=self.skills, states=states, **current, **kwargs)


class SkillStatusView(LoginRequiredMixin, View):
    """Sets the status the post names, and answers with the HTML of what that changes on the page it came from:
    ``shown_in`` is the list, whose filters are in the address, or the skill's own page."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, pk: int | None = None, name: str = "") -> HttpResponse:
        skill = None if pk is None else Skill.objects.visible_get(request.user, pk)
        if skill is None and not SkillCatalog.has_builtin(name):
            raise Http404("skill not found")
        if (wanted := request.POST.get("status")) not in (LoadStatus.ACTIVE, LoadStatus.DISABLED):
            return HttpResponseBadRequest("a skill has no such status")
        status = LoadStatus(wanted)
        service = SkillService(request.user)  # ty: ignore[invalid-argument-type]
        try:
            if skill is None:
                service.set_builtin_status(name, status)
            else:
                service.set_status(skill, status)
        except AlwaysOnError:
            return HttpResponseBadRequest("this skill can't be disabled")
        except Skill.DoesNotExist as err:
            raise Http404("skill not found") from err
        if request.POST.get("shown_in") == "list":
            skills = SkillList(request.user, request.GET)  # ty: ignore[invalid-argument-type]
            rows = skills.named(name if skill is None else skill.name)
            return render(request, "skills/_switched_rows.html", {"skills": skills, "rows": rows})
        page = SkillPage.of(request.user, **request.resolver_match.kwargs)  # ty: ignore[invalid-argument-type, missing-union-attribute]
        return render(request, "skills/_switched_page.html", {"skill": page})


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
        if skill.status == LoadStatus.DISABLED:
            return _("Uploaded %(name)s. It’s still disabled.") % {"name": skill.name}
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


class SkillRawFileView(LoginRequiredMixin, View):
    """One of a skill's files as it is, which can be anything a member uploaded."""

    http_method_names = ["get", "head"]

    def _page(self, **address: Any) -> Any:
        return SkillPage.of(self.request.user, **address)  # ty: ignore[invalid-argument-type]

    def _is_served(self, files: FileSet, path: str) -> bool:
        return files.has(path)

    def get(self, request: HttpRequest, path: str, **address: Any) -> HttpResponse:
        page = self._page(**address)
        files = page.files
        try:
            if not page.has_files or not self._is_served(files, path):
                raise Http404("the skill has no such file")
            content = files.read(path)
        except UnreadableFilesError as err:
            logger.exception("Could not serve %r", request.path)
            raise Http404("the file can't be read") from err
        return InertFileResponse(content, path)


class OldSkillAddressView(LoginRequiredMixin, View):
    """A skill's address from when it held only the name: leads to the uploaded skill of that name, else the built-in
    one. ``tab`` is the page's name in the ``skills`` URLs; a skill without a Models tab has its model on its page."""

    http_method_names = ["get", "head"]
    tab = "detail"

    def get(self, request: HttpRequest, name: str) -> HttpResponse:
        shared = SkillCatalog.for_user(None).with_page
        skill = next((skill for skill in shared if skill.name == name), None)
        if skill is None:
            raise Http404("skill not found")
        has_tab = self.tab != "models" or SkillPage.of(request.user, **skill.address).has_models_tab  # ty: ignore[invalid-argument-type]
        return redirect(f"skills:{self.tab if has_tab else 'detail'}", **skill.address)  # ty: ignore[no-matching-overload]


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
        catalog = SkillCatalog.for_page(request.user, name=skill.name)
        context = {
            "object": skill,
            "dialogs": SkillDialogs(catalog.at(pk=skill.pk), catalog),  # ty: ignore[invalid-argument-type]
            "breadcrumbs": self._breadcrumbs(skill),
        }
        return render(request, self.template_name, context)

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
