from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from functools import cached_property
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages as messages_module
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, SuspiciousOperation
from django.db.models import Count, F, Max, Q
from django.http import Http404, HttpResponse, HttpResponseBase
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy
from django.views import View
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.vary import vary_on_headers
from django.views.generic import DetailView, FormView, TemplateView
from django.views.generic.detail import SingleObjectMixin

from asgiref.sync import async_to_sync
from django_filters.views import FilterView
from mcp_connectors.selection import composer_mcp_context, mcp_picker_context
from sandbox_envs.models import SandboxEnvironment
from sandbox_envs.selection import resolve_repo_envs
from sandbox_envs.services import env_picker_context

from automation.picker.context import agent_picker_context
from codebase.base import MAX_REPOS_PER_BATCH
from core.mixins import Breadcrumb, BreadcrumbMixin
from core.responses import ThreadedFileResponse
from core.sse import STREAM_MAX_DURATION_S, data_frame, sse_response, stream_query
from core.ui_events import redis_connections
from core.utils import is_htmx
from sessions.admission import RepoAccessError
from sessions.artifacts import ArtifactKind, guess_content_type, open_artifact_file
from sessions.conf import settings as sessions_settings
from sessions.delegation import LegRun
from sessions.filters import (
    ARCHIVED_INCLUDED,
    CLEARED_WITH,
    GROUP_CHOICES,
    GROUP_DATE,
    GROUP_STATUS,
    RANGE_CHOICES,
    SCOPE_CHOICES,
    SCOPE_MINE,
    SORT_CHOICES,
    SORT_COST,
    SORT_RECENT,
    SPEND_BANNER_PARAMS,
    SPEND_CONTROL_PARAMS,
    SPEND_PARAMS,
    STATUS_CHOICES,
    ArtifactFilter,
    SessionFilter,
    resolve_archived,
    resolve_scope,
)
from sessions.forms import AgentRunCreateForm
from sessions.models import Run, RunArtifact, RunStatus, Session, SessionOrigin, SpendRecord, SpendTask, ToolResultMedia
from sessions.multi_repo import max_session_repositories
from sessions.page_state import aload_session_state
from sessions.services import RepoTarget, submit_batch_runs
from sessions.signal_defs import batch_viewed, session_viewed
from sessions.spend import build_session_spend
from sessions.spend_ledger import DAIV_LABEL, DAIV_PERSON, SpendLedger
from sessions.templatetags.session_tags import attach_merge_request_states
from sessions.titling import MAX_TITLE_LENGTH
from sessions.transcript_labels import transcript_icons, transcript_labels
from slash_commands.composer import composer_command_rows

logger = logging.getLogger("daiv.sessions")

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.db.models import QuerySet


POLL_INTERVAL = 2.0


@stream_query
def _visible_run_ids(user, run_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    return set(Run.objects.visible_to(user).filter(id__in=run_ids).values_list("id", flat=True))


@stream_query
def _run_statuses(run_ids: set[uuid.UUID]) -> list[tuple[uuid.UUID, str]]:
    return list(Run.objects.filter(id__in=run_ids).values_list("id", "status"))


class SessionStreamView(View):
    """SSE endpoint that streams Run status updates for in-flight sessions."""

    async def get(self, request: HttpResponseBase) -> HttpResponseBase:
        user = await request.auser()
        if not user.is_authenticated:
            return HttpResponse(status=403)

        ids_param = request.GET.get("ids", "")
        uuids: list[uuid.UUID] = []
        for part in ids_param.split(","):
            try:
                uuids.append(uuid.UUID(part.strip()))
            except ValueError:
                continue

        if not uuids:
            return HttpResponse(status=400)

        return sse_response(self._stream(uuids, user))

    async def _stream(self, run_ids: list[uuid.UUID], user):
        """Stream current Run state to the browser.

        Sync from DBTaskResult happens in the worker via django-tasks signals; this view
        only reads already-synced rows and emits SSE events for state changes.
        """
        terminal = RunStatus.terminal()
        # Authorize the requested ids once: run visibility is stable for the life of the
        # stream, so re-running the visibility filter every tick is wasted work.
        # Restricting ``tracking`` to visible ids also lets the loop finish cleanly instead
        # of spinning to the duration cap on ids the caller can't see.
        tracking = await _visible_run_ids(user, run_ids)
        start = time.monotonic()
        last_emitted: dict[uuid.UUID, str] = {}

        while tracking and (time.monotonic() - start) < STREAM_MAX_DURATION_S:
            await asyncio.sleep(POLL_INTERVAL)

            for run_id, status in await _run_statuses(tracking):
                if last_emitted.get(run_id) != status:
                    last_emitted[run_id] = status
                    yield data_frame({"id": str(run_id), "status": status})

                if status in terminal:
                    tracking.discard(run_id)

        # ``complete`` distinguishes a clean finish (all tracked runs reached a
        # terminal state) from a timeout with runs still pending, so the client
        # can decide whether to re-subscribe rather than freeze on stale state.
        yield data_frame({"done": True, "complete": not tracking})


@method_decorator(vary_on_headers("HX-Request"), name="dispatch")
class SessionListView(LoginRequiredMixin, FilterView):
    model = Session
    filterset_class = SessionFilter
    template_name = "sessions/session_list.html"
    context_object_name = "sessions"
    paginate_by = 25
    # Preserve UX: an invalid URL param (e.g. ?status=bogus) should
    # silently drop that filter, not blank the whole list.
    strict = False

    @cached_property
    def scope(self) -> str:
        return resolve_scope(self.request.GET)

    @cached_property
    def archived(self) -> bool | None:
        return resolve_archived(self.request.GET)

    def _listed(self, *, archived: bool | None) -> QuerySet[Session]:
        return Session.objects.listed_for(self.request.user, mine=self.scope == SCOPE_MINE, archived=archived)

    def get_template_names(self) -> list[str]:
        # HTMX requests get just the results fragment so the filter bar and page
        # chrome stay put; a normal GET renders the full page (deep-link / no-JS safe).
        if is_htmx(self.request):
            return ["sessions/_session_results.html"]
        return ["sessions/session_list.html"]

    sort = SORT_RECENT
    group = GROUP_DATE

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        try:
            batch_id = uuid.UUID(request.GET.get("batch", ""))
        except ValueError:
            return response
        batch_viewed.send_robust(sender=Session, batch_id=batch_id, user=request.user)
        return response

    def get_queryset(self) -> QuerySet[Session]:
        # ``latest_run_status`` drives the status FILTER; a row DISPLAYS ``latest_runs`` (the SSE dot keys on its
        # ``Run.id``) and the ``linked_mr_*`` annotations, so a row must not read ``session.runs``.
        return self._listed(archived=self.archived).with_row_runs()

    def get_filterset(self, filterset_class):
        """The filterset over sessions carrying their run spend in the spend period, in the chosen order."""
        filterset = super().get_filterset(filterset_class)
        cleaned = {}
        if filterset.is_bound:
            filterset.form.is_valid()
            cleaned = filterset.form.cleaned_data
        self.sort = cleaned.get("sort") or SORT_RECENT
        self.group = cleaned.get("group") or GROUP_DATE
        sessions = filterset.queryset.with_run_spend(cleaned.get("spend_from"), cleaned.get("spend_to"))
        ordering = [F("run_spend").desc(nulls_last=True)] if self.sort == SORT_COST else []
        ordering.append("-last_active_at")
        if self.group == GROUP_STATUS:
            sessions = sessions.with_status_rank()
            ordering.insert(0, "status_rank")
        filterset.queryset = sessions.order_by(*ordering)
        return filterset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context["filter"].form
        cleaned = form.cleaned_data if form.is_valid() else {}
        context["current_scope"] = self.scope
        context["current_status"] = cleaned.get("status") or ""
        context["current_trigger"] = cleaned.get("trigger") or ""
        context["current_repo"] = cleaned.get("repo") or ""
        context["current_mr"] = cleaned.get("mr") or ""
        context["current_ran_on"] = self.request.GET.get("ran_on", "") if cleaned.get("ran_on") else ""
        context["current_schedule"] = cleaned.get("schedule") or ""
        context["current_batch"] = cleaned.get("batch") or ""
        context["current_batch_short"] = str(context["current_batch"])[:8] if context["current_batch"] else ""
        context["current_q"] = cleaned.get("q") or ""
        context["current_range"] = cleaned.get("range") or ""
        # Date fields are read raw: cleaned_data yields `date` objects, but the
        # HTML `<input type="date">` needs the original ISO string to round-trip.
        context["current_from"] = self.request.GET.get("date_from", "")
        context["current_to"] = self.request.GET.get("date_to", "")
        context["current_time_label"] = self._time_label(context)
        context["current_mr_label"] = f"!{context['current_mr']}" if context["current_mr"] else ""
        context["current_archived"] = self.archived is True
        context["current_archived_included"] = self.archived is None
        context["current_sort"] = self.sort
        context["default_sort"] = SORT_RECENT
        context["cleared_with"] = json.dumps(CLEARED_WITH)
        context["current_group"] = self.group
        context["group_by_day"] = self.sort == SORT_RECENT and self.group == GROUP_DATE
        context["group_by_status"] = self.group == GROUP_STATUS
        if context["group_by_status"]:
            context["status_groups"] = self._status_groups(context["filter"].qs)
        context["sorts"] = SORT_CHOICES
        context["group_options"] = [(GROUP_DATE, _("Date")), *GROUP_CHOICES]
        clear_all = {"scope": self.scope} | ({"sort": self.sort} if self.sort != SORT_RECENT else {})
        clear_all |= {"group": self.group} if self.group != GROUP_DATE else {}
        context["clear_all_url"] = f"{self.request.path}?{urlencode(clear_all)}"
        context.update(self._spend_context(cleaned))
        context["has_active_filters"] = any([
            context["has_spend_filters"],
            context["current_q"],
            context["current_status"],
            context["current_trigger"],
            context["current_repo"],
            context["current_mr"],
            context["current_ran_on"],
            context["current_schedule"],
            context["current_batch"],
            context["current_range"],
            context["current_from"],
            context["current_to"],
            context["current_archived"],
            context["current_archived_included"],
        ])
        context["active_filter_count"] = self._active_filter_count(context)
        context["filter_properties"] = self._filter_properties(context)
        if context["has_active_filters"] and self.archived is False:
            archived = SessionFilter(self.request.GET, queryset=self._listed(archived=True))
            context["archived_matches"] = archived.qs.count()
        context["origins"] = [
            (value, label)
            for value, label in SessionOrigin.choices
            if value not in SessionOrigin.run_only() or value == context["current_trigger"]
        ]
        context["statuses"] = STATUS_CHOICES
        context["scopes"] = SCOPE_CHOICES
        context["ranges"] = RANGE_CHOICES

        if context["current_schedule"]:
            context["schedule_name"] = (
                Session.objects
                .visible_to(self.request.user)
                .filter(scheduled_job_id=context["current_schedule"])
                .values_list("scheduled_job__name", flat=True)
                .first()
            ) or ""

        attach_merge_request_states(context["sessions"])
        # In-flight RUN ids across the page's sessions, for the SSE status stream.
        page_ids = [s.pk for s in context["sessions"]]
        in_flight = Run.objects.filter(session_id__in=page_ids).exclude(status__in=RunStatus.terminal())
        context["in_flight_ids"] = ",".join(str(rid) for rid in in_flight.values_list("id", flat=True))

        return context

    @staticmethod
    def _time_label(context: dict[str, Any]) -> str:
        """The Active filter's label: its range, or its custom dates with an open end as an ellipsis."""
        if context["current_range"]:
            return str(dict(RANGE_CHOICES)[context["current_range"]])
        if context["current_from"] or context["current_to"]:
            return f"{context['current_from'] or '…'} – {context['current_to'] or '…'}"
        return ""

    def _active_filter_count(self, context: dict[str, Any]) -> int:
        """How many chips the filter bar shows: the filters set, deep links and the archived view included."""
        spend = context["current_spend"]
        return sum(
            map(
                bool,
                [
                    context["current_status"],
                    context["current_trigger"],
                    context["current_range"] or context["current_from"] or context["current_to"],
                    context["current_repo"],
                    context["current_mr"],
                    spend["spend_person"],
                    spend["spend_model"],
                    spend["spend_provider"],
                    context["current_schedule"],
                    context["current_batch"],
                    context["current_ran_on"],
                    self.archived is not False,
                ],
            )
        )

    def _filter_properties(self, context: dict[str, Any]) -> list[dict[str, Any]]:
        """The Filter menu's filters, in order: ``key``, ``name``, ``icon``, the ``lead`` its values show and, for those
        whose values load when first opened, ``choices`` (the ``url`` they load from, the ``options`` known now and the
        ``current`` value). The spend filters come only when the viewer can see spend."""
        repo = context["current_repo"]
        properties = [
            {"key": "status", "name": _("Status"), "icon": "check-circle"},
            {"key": "trigger", "name": _("Type"), "icon": "bars-3"},
            {"key": "time", "name": pgettext_lazy("sessions last active", "Active"), "icon": "calendar"},
            {
                "key": "repo",
                "name": _("Repository"),
                "icon": "repo",
                "lead": "repo",
                "choices": {
                    "url": reverse("session_repo_choices"),
                    "reload_on": "scope archived",
                    "options": [(repo, repo)] if repo else [],
                    "current": repo,
                },
            },
        ]
        spend_controls = context.get("spend_controls") or {}
        names = {
            "spend_person": (_("Spent by"), "users"),
            "spend_model": (_("Model"), "cpu-chip"),
            "spend_provider": (_("Provider"), "providers"),
        }
        for key, control in spend_controls.items():
            name, icon = names[key]
            choices = {**control, "current": context["current_spend"][key]}
            properties.append({"key": key, "name": name, "icon": icon, "choices": choices})
        return properties

    @staticmethod
    def _status_groups(sessions: QuerySet[Session]) -> list[tuple[str | None, str, int]]:
        """Each status present in the filtered list, in attention order, with its label and its total across pages."""
        totals = dict(sessions.order_by().values_list("latest_run_status").annotate(total=Count("pk")))
        groups = [(status, RunStatus(status).label, totals.get(status, 0)) for status in RunStatus.attention_order()]
        groups.append((None, _("No runs"), totals.get(None, 0)))
        return [group for group in groups if group[2]]

    def _spend_context(self, cleaned: dict[str, Any]) -> dict[str, Any]:
        """The Spent by, Model and Provider controls and the Spend banner.

        A control holds only its current choice; the rest load when it first opens (``SessionSpendChoicesView``),
        as listing them reads every record the user may see. A results swap leaves the filter bar in place, so it
        gets only the flags the results read.
        """
        current = {name: self.request.GET.get(name, "") if cleaned.get(name) else "" for name in SPEND_PARAMS}
        if is_htmx(self.request):
            return {"current_spend": current, "has_spend_filters": any(current.values())}
        records = SpendRecord.objects.visible_to(self.request.user)
        controls = {}
        if any(current[key] for key in SPEND_CONTROL_PARAMS) or records.exists():
            controls = {
                key: {
                    "url": reverse("session_spend_choices", args=[key]),
                    "options": [(current[key], self._spend_label(records, key, current[key]))] if current[key] else [],
                }
                for key in SPEND_CONTROL_PARAMS
            }
        return {
            "spend_controls": controls,
            "current_spend": current,
            "spend_banner": self._spend_banner(cleaned, current),
            "has_spend_filters": any(current.values()),
        }

    @staticmethod
    def _spend_label(records: QuerySet[SpendRecord], key: str, value: str) -> str:
        """The label the menu gives the current choice of a spend control, or ``value`` itself when no record has it."""
        if key == "spend_person":
            choices = SessionSpendChoicesView.people(records.filter(SpendLedger.person_filter(value)))
        elif key == "spend_provider":
            choices = SessionSpendChoicesView.providers(records.filter(provider_slug=value))
        else:
            return value
        return dict(choices).get(value, value)

    def _spend_banner(self, cleaned: dict[str, Any], current: dict[str, str]) -> dict[str, Any] | None:
        """The Spend page's params that have no control in the bar, as one banner with a single clear."""
        if not any(current[name] for name in SPEND_BANNER_PARAMS):
            return None
        query = self.request.GET.copy()
        for name in (*SPEND_BANNER_PARAMS, "page"):
            query.pop(name, None)
        query["scope"] = self.scope
        return {
            "start": cleaned.get("spend_from"),
            "end": cleaned.get("spend_to"),
            "repo": current["spend_repo"],
            "trigger": SessionOrigin(cleaned["spend_trigger"]).label if current["spend_trigger"] else "",
            "task": SpendTask(cleaned["spend_task"]).label if current["spend_task"] else "",
            "clear_url": f"{self.request.path}?{query.urlencode()}",
        }


CHOICES_LIMIT = 50


def _render_choices(
    request, key: str, options: list[tuple[str, str]], label: Callable[[str], str], *, lead: str = ""
) -> HttpResponse:
    """A lazily loaded filter's menu items: the first ``CHOICES_LIMIT`` of ``options``, which holds one more when there
    are more, and the current choice (named by ``label``) when an unsearched list leaves it out."""
    current = request.GET.get(key, "")
    more = len(options) > CHOICES_LIMIT
    options = options[:CHOICES_LIMIT]
    if current and not request.GET.get("find") and current not in dict(options):
        options = [(current, label(current)), *options]
    context = {
        "key": key,
        "lead": lead,
        "options": options,
        "current": current,
        "current_scope": resolve_scope(request.GET),
        "more": more,
        "limit": CHOICES_LIMIT,
    }
    return render(request, "sessions/_filter_choices.html", context)


class SessionSpendChoicesView(LoginRequiredMixin, View):
    """The choices of one of the sessions list's spend controls, from the records the user may see, as menu items:
    those matching ``find``, most recently spent first."""

    def get(self, request, key: str):
        choices = {"spend_person": self.people, "spend_model": self.models, "spend_provider": self.providers}
        if key not in choices:
            raise Http404
        records = SpendRecord.objects.visible_to(request.user).order_by()
        options = choices[key](records, find=request.GET.get("find", "").strip(), limit=CHOICES_LIMIT + 1)

        def label(value: str) -> str:
            try:
                return SessionListView._spend_label(records, key, value)
            except ValueError:
                return value

        return _render_choices(request, key, options, label)

    @staticmethod
    def people(records: QuerySet[SpendRecord], *, find: str = "", limit: int | None = None) -> list[tuple[str, str]]:
        if find:
            named = Q(user__name__icontains=find) | Q(user__username__icontains=find) | Q(person_name__icontains=find)
            named |= Q(external_username__icontains=find) | Q(external_uid__icontains=find)
            if find.lower() in DAIV_LABEL.lower():
                named |= SpendLedger.person_filter(DAIV_PERSON)
            records = records.filter(named)
        people = {}
        rows = records.values(*SpendLedger.PERSON_VALUES).annotate(last=Max("occurred_at")).order_by("-last")
        for values in rows.iterator():
            person = SpendLedger.person(values)
            if find.lower() in str(person.name).lower():
                people.setdefault(person.key, person.name)
            if len(people) == limit:
                break
        return list(people.items())

    @staticmethod
    def models(records: QuerySet[SpendRecord], *, find: str = "", limit: int | None = None) -> list[tuple[str, str]]:
        if find:
            records = records.filter(model__icontains=find)
        rows = records.values_list("model").annotate(last=Max("occurred_at")).order_by("-last", "model")[:limit]
        return [(model, model) for model, _last in rows]

    @staticmethod
    def providers(records: QuerySet[SpendRecord], *, find: str = "", limit: int | None = None) -> list[tuple[str, str]]:
        records = records.exclude(provider_slug="")
        if find:
            records = records.filter(Q(provider_slug__icontains=find) | Q(provider_name__icontains=find))
        rows = records.values_list("provider_slug").annotate(name=Max("provider_name"), last=Max("occurred_at"))
        return [(slug, name) for slug, name, _last in rows.order_by("-last", "provider_slug")[:limit]]


class SessionRepoChoicesView(LoginRequiredMixin, View):
    """The repositories the sessions list's Repository filter offers: those of the sessions in the request's scope
    matching ``find``, most recently active first."""

    def get(self, request):
        sessions = Session.objects.listed_for(
            request.user, mine=resolve_scope(request.GET) == SCOPE_MINE, archived=resolve_archived(request.GET)
        )
        repos = sessions.exclude(repo_id="")
        if find := request.GET.get("find", "").strip():
            repos = repos.filter(repo_id__icontains=find)
        rows = repos.values_list("repo_id").annotate(last=Max("last_active_at")).order_by("-last", "repo_id")
        options = [(repo, repo) for repo, _last in rows[: CHOICES_LIMIT + 1]]
        return _render_choices(request, "repo", options, str, lead="repo")


class SessionMergeRequestRedirectView(LoginRequiredMixin, View):
    """Target of the session link DAIV writes into merge request descriptions.

    Resolving the merge request here rather than at publish time is what lets the description
    carry a stable URL: the IID does not exist yet when the description is rendered, and later
    sessions keep attaching to the same request. Redirects are deliberately temporary — the
    same thread resolves to the session list once its run backfills the IID.
    """

    def get(self, request, thread_id):
        session = Session.objects.visible_to(request.user).filter(pk=thread_id).first()
        if session is None:
            raise Http404

        # thread_id alone cannot say *which* request the reader came from, so a thread that
        # produced several resolves to the session itself rather than guessing one.
        iids = session.merge_request_iids()
        if len(iids) != 1 or not session.repo_id:
            return redirect(reverse("session_detail", kwargs={"thread_id": session.pk}))

        query = urlencode({"repo": session.repo_id, "mr": iids.pop(), "archived": ARCHIVED_INCLUDED})
        return redirect(f"{reverse('session_list')}?{query}")


class SessionNewView(LoginRequiredMixin, BreadcrumbMixin, TemplateView):
    """Choose Chat ('work with the agent') or Background run ('hand off a task').

    The shell's New split button links both destinations directly; this page is where the
    Sessions list's New button and the empty states land, so the choice is explained there.
    """

    template_name = "sessions/session_new.html"

    def get_breadcrumbs(self):
        return [{"label": "Sessions", "url": reverse("session_list")}, {"label": "New", "url": None}]


class SessionDetailView(LoginRequiredMixin, DetailView):
    """Renders the session transcript page, or the empty state for the ``session_new_chat`` route."""

    model = Session
    template_name = "sessions/session_detail.html"
    context_object_name = "session"
    pk_url_kwarg = "thread_id"

    def get_queryset(self) -> QuerySet[Session]:
        return Session.objects.visible_to(self.request.user).select_related(
            "user", "sandbox_environment", "scheduled_job"
        )

    def get_object(self, queryset=None):
        if "thread_id" not in self.kwargs:
            return None  # empty state (session_new_chat route)
        return super().get_object(queryset)

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        if self.object is not None:
            session_viewed.send_robust(sender=Session, session=self.object, user=request.user)
        return response

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        session = ctx.setdefault("session", None)

        env_id = session.sandbox_environment_id if session is not None else None
        ctx["selected_sandbox_env_id"] = str(env_id) if env_id else ""
        ctx["selected_sandbox_env"] = (
            SandboxEnvironment.objects.visible_to(self.request.user).filter(pk=env_id).first() if env_id else None
        )
        if session is None:
            ctx["max_chat_repos"] = max_session_repositories()
            ctx["max_handoff_repos"] = MAX_REPOS_PER_BATCH
            ctx["sandbox_envs"] = list(SandboxEnvironment.objects.visible_to(self.request.user))

        ctx.update(
            agent_picker_context(
                initial_model=session.agent_model if session is not None else "",
                initial_thinking_level=session.agent_thinking_level if session is not None else "",
            )
        )

        ctx.update(composer_mcp_context(self.request.user, session.mcp_overrides if session is not None else {}))

        ctx["slash_command_rows"] = composer_command_rows()
        show_raw = sessions_settings.SHOW_RAW_TOOL_DATA
        ctx["transcript_labels_payload"] = {
            "labels": transcript_labels(),
            "icons": transcript_icons(),
            "show_raw": settings.DEBUG if show_raw is None else show_raw,
            "session_path": reverse("session_detail", args=["THREAD-ID"]).replace("THREAD-ID", "{thread_id}"),
            "leg_states": LegRun.outcome_states(),
        }

        if session is None:
            ctx.update({
                "turns": [],
                "expired": False,
                "watch_only": False,
                "waiting_since": "",
                "active_run_id": "",
                "live_run_id": "",
                "live_run_started_at": "",
                "live_run_stoppable": False,
                "merge_request": None,
                "thread_ref": "",
                "diff_stats": None,
                "is_in_flight": False,
                "in_flight_ids": "",
                "context_usage": None,
                "session_spend": None,
                "header": None,
            })
            return ctx

        state = async_to_sync(aload_session_state)(session, self.request.user, always_look_up_merge_request=True)
        runs, is_in_flight, live = state.runs, state.activity.in_flight, state.live_run
        waiting_since = state.activity.waiting_since
        ctx["session_revision"] = state.revision
        ctx["session_polls"] = not redis_connections.configured
        ctx["thread_ref"] = state.thread_ref
        ctx["expired"] = state.expired_banner
        ctx["watch_only"] = ctx["expired"] and not runs and session.origin == SessionOrigin.PIPELINE_WEBHOOK
        ctx["waiting_since"] = waiting_since.isoformat() if waiting_since else ""
        ctx["turns"] = state.turns
        ctx["can_act"] = state.can_act
        ctx["header"] = state.header
        ctx["archived"] = session.archived_at is not None
        ctx["max_title_length"] = MAX_TITLE_LENGTH
        ctx["active_run_id"] = session.active_run_id or ""
        ctx["merge_request"] = state.merge_request
        ctx["diff_stats"] = state.hydrated.diff_stats
        ctx["context_usage"] = state.hydrated.context_usage
        ctx["session_spend"] = build_session_spend(runs)
        ctx["is_in_flight"] = is_in_flight
        ctx["live_run_id"] = live.id if live else ""
        ctx["live_run_started_at"] = live.started_at.isoformat() if live else ""
        ctx["live_run_stoppable"] = bool(live and live.stoppable)
        non_terminal = [r for r in runs if r.status not in RunStatus.terminal()]
        ctx["in_flight_ids"] = ",".join(str(r.id) for r in non_terminal) if is_in_flight else ""

        return ctx


class RunDownloadMarkdownView(LoginRequiredMixin, DetailView):
    """Serve a run's result as a downloadable Markdown file."""

    model = Run

    def get_queryset(self) -> QuerySet[Run]:
        return (
            Run.objects
            .visible_to(self.request.user)
            .filter(status=RunStatus.SUCCESSFUL, session_id=self.kwargs["thread_id"])
            .select_related("session")
        )

    def get(self, request, *args, **kwargs):
        run = self.get_object()
        content = self._build_markdown(run)
        if not content:
            raise Http404
        filename = self._build_filename(run)
        response = HttpResponse(content, content_type="text/markdown; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    def _build_markdown(self, run: Run) -> str:
        response_text = run.response_text
        if not response_text:
            return ""

        meta_lines = ["---", f"repository: {run.repo_id}", f"trigger: {run.get_trigger_type_display()}"]
        if run.ref:
            meta_lines.append(f"ref: {run.ref}")
        meta_lines.append(f"created: {run.created_at.strftime('%Y-%m-%d %H:%M:%S %Z')}")
        if run.finished_at:
            meta_lines.append(f"finished: {run.finished_at.strftime('%Y-%m-%d %H:%M:%S %Z')}")
        if run.merge_request_iid:
            meta_lines.append(f"merge_request: '!{run.merge_request_iid}'")
        if run.total_tokens:
            meta_lines.append(f"total_tokens: {run.total_tokens}")
        if run.cost_usd is not None:
            meta_lines.append(f"cost_usd: '{run.cost_usd}'")
        meta_lines.append("---")

        return "\n".join(meta_lines) + "\n\n" + response_text

    def _build_filename(self, run: Run) -> str:
        repo_slug = slugify(run.repo_id.replace("/", "-")) or "unknown"
        date_str = run.created_at.strftime("%Y-%m-%d")
        return f"daiv-{repo_slug}-{date_str}.md"


ARTIFACT_SANDBOX = "allow-scripts allow-popups"
# connect-src 'none' stops fetch/XHR/WebSocket, but https: scripts, styles and fonts still load, so a report can
# reach third-party hosts.
ARTIFACT_CONTENT_SECURITY_POLICY = (
    f"sandbox {ARTIFACT_SANDBOX}; default-src 'none'; script-src 'unsafe-inline' https:; "
    "style-src 'unsafe-inline' https:; img-src data: blob:; font-src data: https:; "
    "media-src data: blob:; connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
)
ARTIFACT_RAW_HEADERS = {
    "Content-Security-Policy": ARTIFACT_CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "private, no-store",
}
# Unlike an artifact, which a revision rewrites at the same URL, kept tool media never changes.
TOOL_MEDIA_RAW_HEADERS = {**ARTIFACT_RAW_HEADERS, "Cache-Control": "private, max-age=86400, immutable"}
ARTIFACT_INLINE_TEXT_MAX_BYTES = 1024 * 1024


class RunArtifactMixin(LoginRequiredMixin):
    """Scopes an artifact lookup to the URL's session and to the sessions the viewer may see."""

    def get_queryset(self) -> QuerySet[RunArtifact]:
        return (
            RunArtifact.objects
            .visible_to(self.request.user)
            .filter(run__session_id=self.kwargs["thread_id"])
            .select_related("run")
        )


class RunArtifactDetailView(RunArtifactMixin, BreadcrumbMixin, DetailView):
    """Render one artifact: Markdown and text inline, HTML and images through the sandboxed raw endpoint."""

    template_name = "sessions/artifact_detail.html"
    context_object_name = "artifact"

    def get_queryset(self) -> QuerySet[RunArtifact]:
        return super().get_queryset().select_related("run__session")

    def get_breadcrumbs(self) -> list[Breadcrumb]:
        return [
            {"label": str(_("Artifacts")), "url": reverse("artifact_list")},
            {"label": self.object.title, "url": None},
        ]

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        artifact: RunArtifact = self.object
        fh = open_artifact_file(artifact)
        inline_text = artifact.kind in (ArtifactKind.MARKDOWN, ArtifactKind.TEXT)
        too_large = inline_text and artifact.size > ARTIFACT_INLINE_TEXT_MAX_BYTES
        text = None
        if fh is not None:
            with fh:
                if inline_text and not too_large:
                    text = fh.read().decode("utf-8", errors="replace")
        return {
            **super().get_context_data(**kwargs),
            "text": text,
            "too_large": too_large,
            "unavailable": fh is None,
            "previewable": not (fh is None or too_large or artifact.kind == ArtifactKind.OTHER),
            "sandbox": ARTIFACT_SANDBOX,
        }


@method_decorator(xframe_options_sameorigin, name="dispatch")
class RunArtifactRawView(RunArtifactMixin, SingleObjectMixin, View):
    """Stream the stored bytes as their declared type; ``?download=1`` forces an attachment."""

    def get(self, request, *args, **kwargs):
        artifact: RunArtifact = self.get_object()
        if (fh := open_artifact_file(artifact)) is None:
            raise Http404("Artifact file is missing.")
        content_type = artifact.content_type
        if content_type.startswith("text/"):
            content_type = f"{content_type}; charset=utf-8"
        return ThreadedFileResponse(
            fh,
            content_type=content_type,
            as_attachment=request.GET.get("download") == "1",
            filename=artifact.filename,
            headers=ARTIFACT_RAW_HEADERS,
        )


@method_decorator(xframe_options_sameorigin, name="dispatch")
class ToolResultMediaRawView(LoginRequiredMixin, SingleObjectMixin, View):
    """Stream an image or file a tool result carried, for the session transcript, under the artifact headers."""

    def get_queryset(self) -> QuerySet[ToolResultMedia]:
        return ToolResultMedia.objects.visible_to(self.request.user).filter(run__session_id=self.kwargs["thread_id"])

    def get(self, request, *args, **kwargs):
        media: ToolResultMedia = self.get_object()
        try:
            fh = media.file.open("rb")
        except FileNotFoundError:
            logger.error(
                "Tool media %s: stored file %s is missing; is MEDIA_ROOT shared between the web and worker containers?",
                media.pk,
                media.file.name,
            )
            raise Http404("Tool media file is missing.") from None
        content_type = guess_content_type(media.file.name)
        # The sandbox CSP stops browsers' PDF and media viewers, so only images open inline.
        return ThreadedFileResponse(
            fh,
            content_type=content_type,
            as_attachment=not content_type.startswith("image/"),
            filename=PurePosixPath(media.file.name).name,
            headers=TOOL_MEDIA_RAW_HEADERS,
        )


@method_decorator(vary_on_headers("HX-Request"), name="dispatch")
class ArtifactListView(LoginRequiredMixin, FilterView):
    model = RunArtifact
    filterset_class = ArtifactFilter
    context_object_name = "artifacts"
    paginate_by = 25
    strict = False

    def get_template_names(self) -> list[str]:
        if is_htmx(self.request):
            return ["sessions/_artifact_results.html"]
        return ["sessions/artifact_list.html"]

    @cached_property
    def visible_artifacts(self) -> QuerySet[RunArtifact]:
        return RunArtifact.objects.visible_to(self.request.user)

    def get_queryset(self) -> QuerySet[RunArtifact]:
        return self.visible_artifacts.select_related("run__session").order_by("-created_at", "-id")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context["filter"].form
        cleaned = form.cleaned_data if form.is_valid() else {}
        context["has_active_filters"] = any(cleaned.get(name) for name in ("q", "kind", "repo"))
        if is_htmx(self.request):
            return context
        context["current_kind"] = cleaned.get("kind") or ""
        context["current_repo"] = cleaned.get("repo") or ""
        context["kinds"] = ArtifactKind.choices
        # Unfiltered, so the dropdown always offers every repo the viewer could pick.
        # ``order_by()`` clears the model's default ordering, which would otherwise defeat DISTINCT.
        context["repos"] = [
            (repo_id, repo_id)
            for repo_id in sorted(
                self.visible_artifacts
                .exclude(run__session__repo_id="")
                .order_by()
                .values_list("run__session__repo_id", flat=True)
                .distinct()
            )
        ]
        return context


class AgentRunCreateView(LoginRequiredMixin, BreadcrumbMixin, FormView):
    """Serve the "Start a run" page and submit new UI-initiated agent runs.

    ``GET /runs/new/`` renders a blank form. ``POST`` enqueues ``run_job_task`` and creates a Run, redirecting to the
    session detail page.
    """

    template_name = "sessions/agent_run_form.html"
    form_class = AgentRunCreateForm

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(env_picker_context(ctx["form"]))
        ctx.update(agent_picker_context(ctx["form"]))
        ctx.update(mcp_picker_context(ctx["form"]))
        return ctx

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def form_valid(self, form):
        repos = [RepoTarget(repo_id=r["repo_id"], ref=r["ref"]) for r in form.cleaned_data["repos"]]
        env = form.cleaned_data.get("sandbox_environment")
        repos = resolve_repo_envs(user=self.request.user, repos=repos, explicit_env_id=str(env.id) if env else None)
        try:
            result = submit_batch_runs(
                user=self.request.user,
                prompt=form.cleaned_data["prompt"],
                repos=repos,
                agent_model=form.cleaned_data["agent_model"],
                agent_thinking_level=form.cleaned_data["agent_thinking_level"],
                trigger_type=SessionOrigin.UI_JOB,
                mcp_overrides=form.cleaned_data.get("mcp_overrides", {}),
            )
        except Http404, PermissionDenied, SuspiciousOperation:
            raise
        except RepoAccessError as err:
            # Access can be revoked between form.clean() and submit; surface it on the field
            # rather than as a generic failure.
            form.add_error("repos", err.named())
            return self.form_invalid(form)
        except Exception:
            logger.exception(
                "Failed to submit background run",
                extra={"user_pk": self.request.user.pk, "repos": form.cleaned_data.get("repos")},
            )
            form.add_error(None, _("Failed to submit the run. Please try again in a moment."))
            return self.form_invalid(form)

        if result.failed:
            failed_ids = ", ".join(f.repo_id for f in result.failed)
            messages_module.warning(
                self.request, _("Some repositories failed to submit: %(ids)s") % {"ids": failed_ids}
            )

        # Always land on the batch-scoped sessions list — the "hand off" model:
        # fire the run, see it queued/running in the list, walk away.
        return redirect(reverse("session_list") + f"?batch={result.batch_id}")

    def get_breadcrumbs(self):
        return [{"label": "Sessions", "url": reverse("session_list")}, {"label": "Start a run", "url": None}]
