import json
import logging
from datetime import time
from functools import cached_property

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.messages.views import SuccessMessageMixin
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views import View
from django.views.generic import CreateView, DeleteView, ListView
from django.views.generic.base import ContextMixin

from mcp_connectors.composer import ComposerTools
from mcp_connectors.models import MCPServer
from mcp_connectors.selection import override_against_default
from sandbox_envs.selection import resolve_repo_envs
from sandbox_envs.services import env_picker_context
from sessions.admission import RepoAccessError, fill_account_defaults
from sessions.models import Session, SessionOrigin
from sessions.services import RepoTarget, submit_batch_runs
from sessions.validators import max_handoff_repositories

from accounts.templatetags.avatar_tags import user_color_index, user_initials
from automation.picker.context import AgentPicker
from automation.picker.defaults import AgentDefault
from core.mixins import AdminRequiredMixin, BreadcrumbMixin, StoredObjectUpdateView
from core.utils import safe_next
from schedules.cadence import cadence_preview, countdown_formats
from schedules.forms import CadenceForm, ScheduledJobCreateForm, ScheduledJobUpdateForm, ScheduleTemplateForm
from schedules.models import ScheduledJob, ScheduleTemplate
from schedules.signals import schedule_viewed

logger = logging.getLogger("daiv.schedules")

NEW_SCHEDULE_TIME = time(9, 0)


class _ScheduleOwnerMixin:
    """Scopes querysets to the current user."""

    def get_queryset(self):
        return ScheduledJob.objects.by_owner(self.request.user)  # ty: ignore[missing-attribute]


def _subscriber_initial_json(schedule) -> str:
    """Serialize a schedule's current subscribers for the Alpine picker.

    ``initials`` and ``color_index`` are precomputed server-side so the chip
    avatars render identically to ``_avatar.html`` without a JS hashing helper.
    """
    if schedule is None:
        return "[]"
    rows = [
        {
            "id": u.pk,
            "username": u.username,
            "name": u.name,
            "email": u.email,
            "initials": user_initials(u),
            "color_index": user_color_index(u),
        }
        for u in schedule.subscribers.all()
    ]
    return json.dumps(rows)


class _SchedulePageMixin(ContextMixin):
    """The schedule page's shared context: the pickers, the Tools menu and the Next runs preview."""

    object: ScheduledJob | None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context["form"]
        context.update(env_picker_context(form))
        context["agent_picker"] = self._agent_picker(form)
        context.update(ComposerTools.form_context(form))
        context.update(self._cadence_preview(form))
        context["countdown_formats"] = countdown_formats()
        context["max_repos"] = max_handoff_repositories()
        context["paused"] = self.object is not None and self.object.is_paused
        return context

    def _agent_picker(self, form) -> AgentPicker:
        owner = form.owner
        return AgentPicker.for_form(
            form,
            account=AgentDefault.for_account(owner) if owner.is_service_account else None,
            recent_models=Session.objects.recent_agent_models(self.request.user),  # ty: ignore[missing-attribute]
            is_admin=self.request.user.is_admin,  # ty: ignore[missing-attribute]
        )

    def _cadence_preview(self, form) -> dict:
        """A stored schedule previews itself; ``CadenceForm`` checks only what the user is entering."""
        if self.object is not None and not form.is_bound:
            return cadence_preview(self.object)
        preview = CadenceForm.from_form(form).preview()
        if not form.is_bound:
            preview["error"] = ""
        return preview


def _int_or_none(raw: str | None) -> int | None:
    """A non-numeric ``?template=``/``?from=`` degrades to a blank form rather than a 500."""
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


class ScheduleCreateView(
    BreadcrumbMixin, _SchedulePageMixin, _ScheduleOwnerMixin, SuccessMessageMixin, LoginRequiredMixin, CreateView
):
    model = ScheduledJob
    form_class = ScheduledJobCreateForm
    template_name = "schedules/schedule_detail.html"
    success_message = gettext_lazy("Schedule '%(name)s' created.")
    breadcrumbs = [
        {"label": gettext_lazy("Schedules"), "url": reverse_lazy("schedule_list")},
        {"label": gettext_lazy("New schedule"), "url": None},
    ]

    # Both are read from several of the request's hooks (``get_initial`` runs inside
    # ``get_form_kwargs``), so resolve each once per request rather than per caller.
    @cached_property
    def _template(self) -> ScheduleTemplate | None:
        pk = _int_or_none(self.request.GET.get("template"))
        return None if pk is None else ScheduleTemplate.objects.filter(pk=pk).first()

    @cached_property
    def _source_schedule(self) -> ScheduledJob | None:
        pk = _int_or_none(self.request.GET.get("from"))
        if pk is None:
            return None
        # ``select_related``: ``DUPLICABLE_FIELDS`` reads ``sandbox_environment``, which would
        # otherwise be a second round trip for a row the env picker loads again anyway.
        return self.get_queryset().select_related("sandbox_environment").filter(pk=pk).first()

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["owner"] = self.request.user
        kwargs["user"] = self.request.user
        # Not `initial` keys: both overrides are pool-relative diffs, and the form fields hold
        # names, so only ``AgentRunFieldsMixin`` can resolve one into the other.
        if self._source_schedule is not None:
            kwargs["mcp_overrides"] = self._source_schedule.mcp_overrides
            kwargs["plugin_overrides"] = self._source_schedule.plugin_overrides
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        if self._template is not None:
            initial.update(self._template.to_schedule_kwargs())
        if self._source_schedule is not None:
            initial.update(self._source_schedule.to_schedule_kwargs())
        if initial.get("time") is None:
            initial["time"] = NEW_SCHEDULE_TIME
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["subscriber_initial_json"] = "[]"
        context["schedule_templates"] = ScheduleTemplate.picker_payload()
        context["selected_template_id"] = str(self._template.pk) if self._template is not None else ""
        return context

    def get_success_url(self):
        return reverse("schedule_detail", args=[self.object.pk])  # ty: ignore[missing-union-attribute]

    def form_valid(self, form):
        form.instance.user = self.request.user
        if self._template is not None:
            form.instance.source_template = self._template
        return super().form_valid(form)


class ScheduleUpdateView(
    BreadcrumbMixin,
    _SchedulePageMixin,
    _ScheduleOwnerMixin,
    SuccessMessageMixin,
    LoginRequiredMixin,
    StoredObjectUpdateView,
):
    model = ScheduledJob
    form_class = ScheduledJobUpdateForm
    template_name = "schedules/schedule_detail.html"
    success_message = gettext_lazy("Schedule '%(name)s' updated.")

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        schedule_viewed.send_robust(sender=ScheduledJob, schedule=self.object, user=request.user)
        return response

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["owner"] = self.object.user  # ty: ignore[missing-union-attribute]
        kwargs["user"] = self.request.user
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["subscriber_initial_json"] = _subscriber_initial_json(self.object)
        return context

    def get_success_url(self):
        return reverse("schedule_detail", args=[self.object.pk])  # ty: ignore[missing-union-attribute]

    def get_breadcrumbs(self):
        return [
            {"label": _("Schedules"), "url": reverse("schedule_list")},
            {"label": f'"{self.object.name}"', "url": None},  # ty: ignore[missing-union-attribute]
        ]


class ScheduleToggleView(_ScheduleOwnerMixin, LoginRequiredMixin, View):
    """Pause or resume a schedule. The answer has no body: the list reloads itself on ``schedules-changed``."""

    http_method_names = ["post"]

    @staticmethod
    def _signal(event: str) -> HttpResponse:
        response = HttpResponse()
        response["HX-Reswap"] = "none"
        response["HX-Trigger"] = event
        return response

    def post(self, request, pk):
        limit = max_handoff_repositories()
        with transaction.atomic():
            schedule = get_object_or_404(self.get_queryset().select_related("user").select_for_update(), pk=pk)
            if len(schedule.repos) > limit:
                message = _(
                    "This schedule lists more repositories than the %(limit)s a schedule can take. Edit it to remove "
                    "some, then pause or resume it."
                ) % {"limit": limit}
                return self._signal(json.dumps({"schedule-toggle-error": {"message": message}}))
            schedule.is_enabled = not schedule.is_enabled
            if schedule.is_enabled:
                if schedule.is_fired_one_off:
                    logger.info(
                        "Refusing to re-enable fired one-off schedule pk=%d (%s); use Duplicate instead.",
                        schedule.pk,
                        schedule.name,
                    )
                    return self._signal("schedule-toggle-error")
                try:
                    schedule.compute_next_run()
                except ValueError, TypeError:
                    logger.exception(
                        "Cannot compute next run for schedule pk=%d (%s); cron config may be invalid",
                        schedule.pk,
                        schedule.name,
                    )
                    return self._signal("schedule-toggle-error")
            else:
                schedule.next_run_at = None
            schedule.save(update_fields=["is_enabled", "next_run_at", "time_zone", "modified"])
        return self._signal("schedules-changed")


class ScheduleRunNowView(_ScheduleOwnerMixin, LoginRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request, pk):
        schedule = get_object_or_404(self.get_queryset(), pk=pk)
        back = safe_next(request, reverse("schedule_list"))
        if schedule.is_fired_one_off:
            messages.error(
                request,
                _("Schedule '%(name)s' already ran once. Duplicate it to run it again.") % {"name": schedule.name},
            )
            return redirect(back)
        repos = [RepoTarget(repo_id=r["repo_id"], ref=r["ref"]) for r in schedule.repos]
        # Resolve against the schedule owner, not request.user, so admin "Run now" picks the
        # owner's USER envs — same semantics as the cron dispatcher.
        repos = resolve_repo_envs(
            user=schedule.user,
            repos=repos,
            explicit_env_id=str(schedule.sandbox_environment_id) if schedule.sandbox_environment_id else None,
        )
        defaults = fill_account_defaults(schedule.user, schedule.agent_model, schedule.agent_thinking_level)
        if defaults.default_unusable:
            cause = schedule.unusable_default_model_cause(defaults.default_model)
            messages.error(
                request, _("Schedule '%(name)s' was not triggered: %(cause)s") % {"name": schedule.name, "cause": cause}
            )
            return redirect(back)
        try:
            result = submit_batch_runs(
                user=request.user,
                prompt=schedule.prompt,
                repos=repos,
                agent_model=defaults.agent_model,
                agent_thinking_level=defaults.agent_thinking_level,
                trigger_type=SessionOrigin.SCHEDULE,
                scheduled_job=schedule,
                mcp_overrides=schedule.mcp_overrides,
                plugin_overrides=schedule.plugin_overrides,
            )
        except RepoAccessError as err:
            messages.error(
                request,
                _("Schedule '%(name)s' was not triggered: %(cause)s") % {"name": schedule.name, "cause": err.named()},
            )
            return redirect(back)
        except Exception:
            logger.exception("Failed to enqueue run-now for schedule pk=%d (%s)", schedule.pk, schedule.name)
            messages.error(
                request, _("Failed to trigger schedule '%(name)s'. Please try again.") % {"name": schedule.name}
            )
            return redirect(back)

        if result.runs:
            defaults.accepted()
        if result.failed:
            failed_ids = ", ".join(f.repo_id for f in result.failed)
            messages.warning(
                request,
                _("Schedule '%(name)s' triggered with failures: %(repos)s.")
                % {"name": schedule.name, "repos": failed_ids},
            )
        else:
            messages.success(request, _("Schedule '%(name)s' triggered successfully.") % {"name": schedule.name})

        if len(result.runs) == 1 and not result.failed:
            return redirect("session_detail", thread_id=result.runs[0].session_id)
        if result.runs:
            return redirect(reverse("session_list") + f"?batch={result.batch_id}")
        return redirect(back)


class ScheduleNextRunsView(LoginRequiredMixin, View):
    """The Next runs card for the Schedule card's unsaved values, and its summary chips out of band."""

    http_method_names = ["get"]

    def get(self, request):
        context = {"paused": request.GET.get("paused") == "1", "oob": True, **CadenceForm(request.GET).preview()}
        return render(request, "schedules/_next_runs_preview.html", context)


class MCPServerUsageView(LoginRequiredMixin, View):
    """The schedules that change an MCP server's default, for its page's rail; an empty body when none do, or when a
    global server of the same name takes those overrides."""

    http_method_names = ["get"]

    def get(self, request, server_pk):
        server = MCPServer.objects.viewable_get(request.user, server_pk)  # ty: ignore[missing-attribute]
        if not server.is_loadable or server.is_shadowed():
            return HttpResponse()
        value = override_against_default(server.is_default)
        title = _("Switched off in") if server.is_default else _("Picked in")

        candidates = ScheduledJob.objects.by_owner(request.user).filter(mcp_overrides__has_key=server.name)
        if server.is_user_scoped:
            candidates = candidates.filter(user_id=server.user_id)
        schedules = [job for job in candidates.order_by("name") if job.mcp_overrides[server.name] == value]
        if not schedules:
            return HttpResponse()
        return render(request, "schedules/_mcp_usage.html", {"title": title, "schedules": schedules})


class ScheduleUnsubscribeView(LoginRequiredMixin, View):
    """Let a subscriber remove themselves from a schedule."""

    http_method_names = ["post"]

    def post(self, request, pk):
        schedule = get_object_or_404(ScheduledJob, pk=pk)
        if not schedule.subscribers.filter(pk=request.user.pk).exists():
            raise Http404
        schedule.subscribers.remove(request.user)
        messages.success(request, _("You are no longer subscribed to '%(name)s'.") % {"name": schedule.name})
        return redirect(safe_next(request, reverse("session_list")))


class ScheduleDeleteView(BreadcrumbMixin, _ScheduleOwnerMixin, SuccessMessageMixin, LoginRequiredMixin, DeleteView):
    model = ScheduledJob
    template_name = "schedules/schedule_confirm_delete.html"
    success_url = reverse_lazy("schedule_list")

    def get_success_message(self, cleaned_data: dict) -> str:
        return _("Schedule '%(name)s' deleted.") % {"name": self.object.name}

    def get_breadcrumbs(self):
        return [
            {"label": _("Schedules"), "url": reverse("schedule_list")},
            {"label": f'"{self.object.name}"', "url": reverse("schedule_detail", args=[self.object.pk])},
            {"label": _("Delete"), "url": None},
        ]


class ScheduleTemplateListView(BreadcrumbMixin, AdminRequiredMixin, ListView):
    model = ScheduleTemplate
    template_name = "schedules/template_list.html"
    context_object_name = "templates"
    paginate_by = 25
    breadcrumbs = [
        {"label": gettext_lazy("Schedules"), "url": reverse_lazy("schedule_list")},
        {"label": gettext_lazy("Templates"), "url": None},
    ]

    def get_queryset(self):
        return ScheduleTemplate.objects.defer("prompt").select_related("created_by")


class _TemplateFormMixin(ContextMixin):
    """The template form's model picker. A template's schedules pick their repositories later, each with its own
    default."""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["agent_picker"] = AgentPicker.for_form(
            context["form"],
            default=AgentDefault("each", "", ""),
            recent_models=Session.objects.recent_agent_models(self.request.user),  # ty: ignore[missing-attribute]
            is_admin=self.request.user.is_admin,  # ty: ignore[missing-attribute]
        )
        context["max_repos"] = max_handoff_repositories()
        return context


class ScheduleTemplateCreateView(
    BreadcrumbMixin, AdminRequiredMixin, _TemplateFormMixin, SuccessMessageMixin, CreateView
):
    model = ScheduleTemplate
    form_class = ScheduleTemplateForm
    template_name = "schedules/template_form.html"
    success_url = reverse_lazy("schedule_template_list")
    success_message = gettext_lazy("Template '%(name)s' created.")
    breadcrumbs = [
        {"label": gettext_lazy("Schedules"), "url": reverse_lazy("schedule_list")},
        {"label": gettext_lazy("Templates"), "url": reverse_lazy("schedule_template_list")},
        {"label": gettext_lazy("New template"), "url": None},
    ]

    def form_valid(self, form):
        form.instance.created_by = self.request.user
        return super().form_valid(form)


class ScheduleTemplateUpdateView(
    BreadcrumbMixin, AdminRequiredMixin, _TemplateFormMixin, SuccessMessageMixin, StoredObjectUpdateView
):
    model = ScheduleTemplate
    form_class = ScheduleTemplateForm
    template_name = "schedules/template_form.html"
    success_url = reverse_lazy("schedule_template_list")
    success_message = gettext_lazy("Template '%(name)s' updated.")

    def get_breadcrumbs(self):
        return [
            {"label": _("Schedules"), "url": reverse("schedule_list")},
            {"label": _("Templates"), "url": reverse("schedule_template_list")},
            {"label": f'"{self.object.name}"', "url": None},
        ]


class ScheduleEditRedirectView(View):
    """The old edit URL. A 307, so an edit page still open on it posts its form to the schedule's page."""

    def dispatch(self, request, *args, pk: int, **kwargs):
        return redirect("schedule_detail", pk=pk, preserve_request=True)


class ScheduleDuplicateView(_ScheduleOwnerMixin, LoginRequiredMixin, View):
    """POST-only redirect to ``schedule_create?from=<pk>``.

    Duplication is a write-leaning action triggered from a dropdown button, so POST
    avoids link prefetchers, browser caching, and accidental GETs from crawlers.
    Cross-user access is enforced here via ``_ScheduleOwnerMixin`` (returns 404);
    ``ScheduleCreateView`` re-validates ownership when reading the ``from`` param.
    """

    http_method_names = ["post"]

    def post(self, request, pk):
        get_object_or_404(self.get_queryset(), pk=pk)
        query = urlencode({"from": pk})
        return redirect(f"{reverse('schedule_create')}?{query}")


class ScheduleTemplateDeleteView(BreadcrumbMixin, AdminRequiredMixin, SuccessMessageMixin, DeleteView):
    model = ScheduleTemplate
    template_name = "schedules/template_confirm_delete.html"
    success_url = reverse_lazy("schedule_template_list")

    def get_success_message(self, cleaned_data: dict) -> str:
        return _("Template '%(name)s' deleted.") % {"name": self.object.name}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        next_url = self.request.GET.get("next", "")
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={self.request.get_host()}):
            context["cancel_url"] = next_url
        else:
            context["cancel_url"] = reverse("schedule_template_update", args=[self.object.pk])
        return context

    def get_breadcrumbs(self):
        return [
            {"label": _("Schedules"), "url": reverse("schedule_list")},
            {"label": _("Templates"), "url": reverse("schedule_template_list")},
            {"label": f'"{self.object.name}"', "url": reverse("schedule_template_update", args=[self.object.pk])},
            {"label": _("Delete"), "url": None},
        ]
