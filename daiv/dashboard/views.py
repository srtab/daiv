import csv
import logging
from functools import cached_property
from urllib.parse import urljoin

from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.db import Error as DatabaseError
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseRedirect, StreamingHttpResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.utils.http import urlencode
from django.utils.translation import gettext
from django.views.decorators.vary import vary_on_headers
from django.views.generic import DetailView, ListView, TemplateView, View

from notifications.needs_you import NeedsYou
from plugins.skill_pages import PluginSkillPage, PluginSkillPageMixin
from sessions.filters import SCOPE_ALL, SCOPE_CHOICES, SCOPE_MINE
from sessions.spend_ledger import COLUMNS, SpendLedger
from skills.models import SkillInvocation
from skills.pages import SkillPage, SkillPageMixin

from accounts.forms import ServiceAccountAPIKeyCreateForm
from accounts.models import User
from accounts.views import ServiceAccountCreateView
from codebase.base import Scope
from codebase.models import PlatformAccount
from core.api.throttling import SpendExportThrottle
from core.file_viewer import FileViewer
from core.mixins import AdminRequiredMixin, BreadcrumbMixin
from core.utils import is_htmx
from daiv import CANONICAL_ORIGIN, __version__
from dashboard import home, impact_accounts, insights, landing, spend
from dashboard.comparisons import CHECKED, COMPARISONS, COMPARISONS_BY_SLUG
from dashboard.conf import settings as dashboard_settings
from dashboard.impact import ImpactReport
from dashboard.impact_repositories import RepositoryOrder, RepositoryTable
from dashboard.schedule_list import DONE, STOPPED, ScheduleBoard
from dashboard.service_accounts import ServiceAccountPage
from dashboard.sidebar import SESSIONS_PAGE, Sidebar
from dashboard.skill_model import PluginSkillModelFact, SkillModelFact
from dashboard.skill_usage import SkillUsage
from schedules.cadence import countdown_formats
from schedules.models import ScheduleTemplate
from schedules.views import ScheduleUpdateView
from slash_commands.registry import slash_command_registry

logger = logging.getLogger("daiv.dashboard")

RECENT_FIRINGS = 5


def _footer_context() -> dict:
    return {
        "social_links": landing.SOCIAL_LINKS,
        "privacy_url": reverse("privacy") if landing.is_project_site() else None,
    }


class LandingPageView(TemplateView):
    page_language = "en"

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            canonical_url=CANONICAL_ORIGIN + self.request.path,
            home_url=CANONICAL_ORIGIN + reverse("homepage"),
            og_image_url=urljoin(CANONICAL_ORIGIN, static("dashboard/img/social-preview.png")),
            logo_url=urljoin(CANONICAL_ORIGIN, "/web-app-manifest-512x512.png"),
            quickstart_url=landing.QUICKSTART_URL,
            deployment_url=landing.DEPLOYMENT_URL,
            umami=self.umami(),
            **_footer_context(),
            **kwargs,
        )

    def umami(self) -> dict[str, str] | None:
        """Umami's tracker settings, for a signed-out visitor on an install that set a website ID."""
        if dashboard_settings.UMAMI_WEBSITE_ID is None or self.request.user.is_authenticated:
            return None
        return {
            "script_url": str(dashboard_settings.UMAMI_SCRIPT_URL),
            "website_id": str(dashboard_settings.UMAMI_WEBSITE_ID),
        }


class HomepageView(LandingPageView):
    template_name = "dashboard/homepage.html"
    extra_context = {
        "definition": landing.DEFINITION,
        "version": __version__,
        "faqs": landing.FAQS,
        "comparisons": COMPARISONS,
    }

    def get(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return redirect("dashboard")
        return super().get(request, *args, **kwargs)


class ComparisonView(LandingPageView):
    template_name = "dashboard/comparison.html"

    def get_context_data(self, **kwargs):
        try:
            comparison = COMPARISONS_BY_SLUG[kwargs["slug"]]
        except KeyError:
            raise Http404("No comparison with that name") from None
        return super().get_context_data(
            comparison=comparison,
            checked=CHECKED,
            others=[other for other in COMPARISONS if other is not comparison],
            **kwargs,
        )


_PROJECT_DOMAIN, _PROJECT_TLD = landing.PROJECT_HOST.rsplit(".", 1)  # ty: ignore[missing-union-attribute]


class PrivacyView(LandingPageView):
    template_name = "dashboard/privacy.html"
    extra_context = {
        "mailbox": landing.PRIVACY_MAILBOX,
        "domain": _PROJECT_DOMAIN,
        "tld": _PROJECT_TLD,
        "updated": landing.PRIVACY_UPDATED,
        "description": landing.PRIVACY_DESCRIPTION,
        "session_cookie": settings.SESSION_COOKIE_NAME,
        "session_days": settings.SESSION_COOKIE_AGE // 86400,
    }

    def get(self, request, *args, **kwargs):
        if not landing.is_project_site():
            raise Http404
        return super().get(request, *args, **kwargs)


class _MailtoRedirect(HttpResponseRedirect):
    allowed_schemes = ["mailto"]


class PrivacyContactView(View):
    """The privacy notice's mail link, so that its page holds no address for scrapers to collect."""

    def get(self, request):
        if not landing.is_project_site():
            raise Http404
        return _MailtoRedirect(f"mailto:{landing.PRIVACY_CONTACT}")


def permission_denied(request, exception):
    """Django's default 403 handler, plus the public footer's links."""
    return render(request, "403.html", _footer_context(), status=403)


def page_not_found(request, exception):
    """Django's default 404 handler, plus the public footer's links; signed out when the user can't be read."""
    try:
        _ = request.user.is_authenticated
    except DatabaseError:
        logger.warning("The 404 page could not read the signed-in user, so it renders signed out", exc_info=True)
        request.user = AnonymousUser()
    return render(request, "404.html", _footer_context(), status=404)


class DashboardView(LoginRequiredMixin, TemplateView):
    template_name = "dashboard/dashboard.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        has_started_runs = home.has_started_runs(user)  # ty: ignore[invalid-argument-type]
        needs_you = home.needs_you_panel(NeedsYou.of_request(self.request))
        context.update({
            "needs_you": needs_you,
            "has_started_runs": has_started_runs,
            "first_visit": not has_started_runs and not needs_you["total"],
            "your_week": home.your_week(user) if has_started_runs else None,  # ty: ignore[invalid-argument-type]
            "ways": home.ways_to_use(user),  # ty: ignore[invalid-argument-type]
        })
        return context


def _period(request, default: str = insights.DEFAULT_PERIOD) -> str:
    period = request.GET.get("period", default)
    return period if period in insights.PERIOD_DAYS else default


class InsightsView(LoginRequiredMixin, TemplateView):
    template_name = "dashboard/insights.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        period = _period(self.request)
        window = insights.window_for(period)
        previous = window.previous()
        context.update({
            "periods": [{"key": key, "label": label} for key, label, _days in insights.PERIOD_CHOICES],
            "current_period": period,
            "window": window,
            "previous_window": previous,
            "activity": insights.activity(user, window, previous),  # ty: ignore[invalid-argument-type]
            "breakdown": insights.session_breakdown(user, window, previous),  # ty: ignore[invalid-argument-type]
            "velocity": insights.velocity(user, window),  # ty: ignore[invalid-argument-type]
        })
        return context


class SpendScopeMixin:
    """The Spend page's period and scope: administrators open on everyone's spend, members on their own."""

    default_period = "30d"

    def spend_period(self) -> str:
        return _period(self.request, self.default_period)  # ty: ignore[missing-attribute]

    def spend_scope(self) -> str:
        default = SCOPE_ALL if self.request.user.is_admin else SCOPE_MINE  # ty: ignore[missing-attribute]
        scope = self.request.GET.get("scope", default)  # ty: ignore[missing-attribute]
        return scope if scope in dict(SCOPE_CHOICES) else default


class InsightsSpendView(LoginRequiredMixin, SpendScopeMixin, TemplateView):
    """What DAIV spent, by whom, where and on what; members open on their own spend."""

    template_name = "dashboard/insights_spend.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        period = self.spend_period()
        scope = self.spend_scope()
        window = insights.window_for(period)
        previous = window.previous()
        report = spend.SpendReport(user, window, previous, scope)  # ty: ignore[invalid-argument-type]
        totals = report.totals()
        context.update({
            "periods": [{"key": key, "label": label} for key, label, _days in insights.PERIOD_CHOICES],
            "scopes": [{"key": key, "label": label} for key, label in SCOPE_CHOICES],
            "current_period": period,
            "current_scope": scope,
            "window": window,
            "previous_window": previous,
            "totals": totals,
            "export_url": f"{reverse('insights_spend_export')}?{urlencode({'period': period, 'scope': scope})}",
            "counting_docs_url": f"{landing.DOCS_ROOT}/reference/monitoring/#usage-and-cost",
            "cache_good": spend.CACHE_GOOD,
            "cache_fair": spend.CACHE_FAIR,
        })
        if not totals["empty"]:
            coverage = report.coverage()
            context.update({
                "chart": report.chart(),
                "breakdowns": report.breakdowns(),
                "top_sessions": report.top_sessions(),
                "sessions_by_cost_url": report.sessions_by_cost_url(),
                "coverage": coverage,
                "cost_floor": bool(totals["unpriced_tokens"] or coverage["unrecorded_runs"]),
            })
        return context


class SpendExportView(LoginRequiredMixin, SpendScopeMixin, View):
    """The Spend page's records as CSV, one row per record, for the page's period and scope."""

    FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

    class _Echo:
        def write(self, value: str) -> str:
            return value

    def get(self, request, *args, **kwargs):
        throttle = SpendExportThrottle()
        if not throttle.allow_request(request):
            return HttpResponse(status=429, headers={"Retry-After": str(int(throttle.wait() or 60))})
        window = insights.window_for(self.spend_period())
        records = SpendLedger.rows(request.user, self.spend_scope(), window.start, window.end)
        start = window.start.isoformat() if window.start is not None else "all"
        response = StreamingHttpResponse(self._csv_lines(records), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="daiv-spend-{start}-{window.end.isoformat()}.csv"'
        return response

    @classmethod
    async def _csv_lines(cls, records):
        writer = csv.writer(cls._Echo())
        yield writer.writerow(COLUMNS)
        async for record in records.aiterator(chunk_size=2000):
            row = SpendLedger.row(record)
            yield writer.writerow([cls._csv_value(row[column]) for column in COLUMNS])

    @classmethod
    def _csv_value(cls, value) -> str:
        if value is None:
            return ""
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, str) and value.startswith(cls.FORMULA_PREFIXES):
            # A leading quote keeps a spreadsheet from running a person's or repository's name as a formula.
            return f"'{value}"
        return str(value)


@method_decorator(vary_on_headers("HX-Request", "HX-Target"), name="dispatch")
class InsightsImpactView(AdminRequiredMixin, TemplateView):
    """**Impact**: whether delivery changed since DAIV started, what became of its merge requests and what they cost.
    HTMX gets the sorted table alone when it asks for it."""

    template_name = "dashboard/insights_impact.html"
    table_template_name = "dashboard/_impact_repository_table.html"
    table_target = "impact-repository-table"

    def get(self, request, *args, **kwargs):
        context = self.get_context_data(**kwargs)
        if not is_htmx(request) or request.headers.get("HX-Target") != self.table_target:
            return self.render_to_response(context)
        if not context["table"].rows:
            # The block has no figures any more, and the whole page says why.
            return HttpResponse(headers={"HX-Refresh": "true"})
        return render(request, self.table_template_name, context)

    def get_context_data(self, **kwargs):
        report = self._report()
        order = RepositoryOrder.named(self.request.GET.get("sort", ""))
        table = RepositoryTable(report.repositories if report else [], order)
        return super().get_context_data(report=report, table=table, **kwargs)

    @staticmethod
    def _report() -> ImpactReport | None:
        """None when the figures can't be worked out: nothing else on the page needs them, and the block says so."""
        try:
            return ImpactReport().load()
        except Exception:
            logger.exception("Failed to work out the figures of the Impact view")
            return None


class ImpactAccountsMixin(AdminRequiredMixin):
    """The lists of **Accounts that count** for the request's search and page; HTMX gets them without the page."""

    template_name = "dashboard/impact_accounts.html"
    lists_template_name = "dashboard/_impact_accounts_lists.html"

    def lists_context(self) -> dict:
        params = self.request.GET  # ty: ignore[missing-attribute]
        accounts = impact_accounts.ImpactAccounts(params.get("q", ""), params.get("page"))
        return {"accounts": accounts, "page_obj": accounts.page_obj, "is_paginated": accounts.is_paginated}


@method_decorator(vary_on_headers("HX-Request"), name="dispatch")
class InsightsImpactAccountsView(ImpactAccountsMixin, TemplateView):
    """**Accounts that count**: where administrators correct which accounts are automated."""

    def get(self, request, *args, **kwargs):
        request.nav_view_name = "insights"
        return super().get(request, *args, **kwargs)

    def get_template_names(self) -> list[str]:
        return [self.lists_template_name if is_htmx(self.request) else self.template_name]

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | self.lists_context()


class InsightsImpactAccountView(ImpactAccountsMixin, View):
    """Saves the switch of one account or commit author, and answers with the lists as they are then."""

    http_method_names = ["post"]

    def post(self, request, pk: int):
        account = get_object_or_404(PlatformAccount.objects.correctable(), pk=pk)  # ty: ignore[missing-attribute]
        counts = {"true": True, "false": False}.get(request.POST.get("counts", ""))
        if counts is None:
            return HttpResponseBadRequest()
        account.correct(automated=not counts, by=request.user)
        return render(request, self.lists_template_name, self.lists_context())


@method_decorator(vary_on_headers("HX-Request"), name="dispatch")
class SkillFilesMixin:
    """An Overview with the skill's files, ``?file=`` open; a script gets that file alone."""

    skill_tab = "overview"
    page_template: str

    def dispatch(self, request, *args, **kwargs):
        return super().dispatch(request, *args, **kwargs)  # ty: ignore[missing-attribute]

    def get_template_names(self) -> list[str]:
        return ["core/_open_file.html" if is_htmx(self.request) else self.page_template]  # ty: ignore[missing-attribute]

    def get_context_data(self, **kwargs):
        page = self.skill_page  # ty: ignore[missing-attribute]
        viewer = FileViewer(page.files, self.request.GET.get("file", ""))  # ty: ignore[missing-attribute]
        if is_htmx(self.request):  # ty: ignore[missing-attribute]
            if not page.has_files:
                raise Http404("the skill's files are missing")
            return {"file": viewer.open}
        return super().get_context_data(viewer=viewer if page.has_files else None, **self._facts(), **kwargs)  # ty: ignore[missing-attribute]


class SkillOverviewView(SkillFilesMixin, SkillPageMixin, TemplateView):
    """The skill page's Overview: its facts, what it does and its files."""

    page_template = "dashboard/skill_overview.html"

    def _facts(self):
        page = self.skill_page
        return {
            "model_fact": SkillModelFact(page),
            "is_run_by_name": page.facts.is_run_by_viewer
            and not slash_command_registry.get_commands(scope=Scope.GLOBAL, command=page.name),
        }


class PluginSkillOverviewView(SkillFilesMixin, PluginSkillPageMixin, TemplateView):
    """The Overview of the page of a plugin's skill or command."""

    page_template = "dashboard/plugin_skill_overview.html"

    def _facts(self):
        return {"model_fact": PluginSkillModelFact(self.skill_page), "is_run_by_name": self.skill_page.is_run_by_viewer}


class SkillModelView(LoginRequiredMixin, View):
    """Sets the one model of a skill, and answers with the rendered fact."""

    http_method_names = ["post"]

    def _fact(self):
        return SkillModelFact(SkillPage.of(self.request.user, **self.kwargs))  # ty: ignore[invalid-argument-type]

    def post(self, request, **kwargs):
        fact = self._fact()
        if not fact.is_shown or fact.is_locked:
            raise PermissionDenied("this model can't be set here")
        if fact.is_on_tab:
            raise Http404("the Models tab sets this skill's model")
        try:
            fact.save(request.POST.get("model", ""), request.POST.get("thinking_level", ""))
        except ValidationError as err:
            return HttpResponseBadRequest(" ".join(err.messages), content_type="text/plain; charset=utf-8")
        except ObjectDoesNotExist as err:
            raise Http404("skill not found") from err
        return render(request, "dashboard/_skill_model_fact.html", {"model_fact": self._fact()})


class PluginSkillModelView(SkillModelView):
    """Sets the model of a plugin's skill or command."""

    def _fact(self):
        return PluginSkillModelFact(PluginSkillPage.of(self.request.user, **self.kwargs))  # ty: ignore[invalid-argument-type]


class SkillUsageMixin:
    """A Usage tab, over the days ``?period=`` names."""

    skill_tab = "usage"

    def _usage(self, uses):
        return SkillUsage(uses, self.request.GET.get("period", ""), shows_people=not self.skill_page.is_personal)  # ty: ignore[missing-attribute]


class SkillUsageView(SkillUsageMixin, SkillPageMixin, TemplateView):
    """The skill page's Usage tab."""

    template_name = "dashboard/skill_usage.html"

    def get_context_data(self, **kwargs):
        uses = SkillInvocation.objects.of(self.skill_page.skill)
        return super().get_context_data(usage=self._usage(uses), **kwargs)


class PluginSkillUsageView(SkillUsageMixin, PluginSkillPageMixin, TemplateView):
    """The Usage tab of the page of a plugin's skill or command."""

    template_name = "dashboard/plugin_skill_usage.html"

    def get_context_data(self, **kwargs):
        page = self.skill_page
        usage = self._usage(page.uses)
        return super().get_context_data(
            usage=usage,
            was_used=usage.total > 0 or page.last_unrecorded_use is not None,
            since_label=page.since_label(usage.total),
            **kwargs,
        )


class SidebarListsView(LoginRequiredMixin, TemplateView):
    """What the sidebar lists, alone, for the sidebar to swap in when any of it may have changed."""

    template_name = "dashboard/_sidebar_lists.html"

    def get_context_data(self, **kwargs):
        query = self.request.GET
        sidebar = Sidebar.for_request(
            self.request, viewing=query.get("viewing", ""), viewing_schedule=self._number("schedule", None)
        )
        lists = sidebar.lists(limit=self._number("limit", SESSIONS_PAGE))
        # The page's section, not this endpoint's: the rows highlight the section the sidebar is on.
        return super().get_context_data(nav_sidebar=lists, nav_active_section=query.get("section", ""), **kwargs)

    def _number[T](self, name: str, default: T) -> int | T:
        try:
            return int(self.request.GET.get(name, ""))
        except ValueError:
            return default


class ServiceAccountDetailView(BreadcrumbMixin, AdminRequiredMixin, DetailView):
    """A service account's page: its name and active state, its repositories, its API keys, its default model and
    its personal MCP servers.

    It lives here, not in ``accounts``, because it lists the account's MCP servers; its writes stay in ``accounts``.
    """

    template_name = "dashboard/service_account_detail.html"
    context_object_name = "account"

    def get_queryset(self):
        return User.objects.service_accounts()

    def get_context_data(self, **kwargs):
        self.request.nav_view_name = "user_list"  # ty: ignore[missing-attribute]
        context = super().get_context_data(**kwargs)
        account = self.object
        session = self.request.session
        just_created = session.get(ServiceAccountCreateView.created_session_key) == account.pk
        if just_created:
            del session[ServiceAccountCreateView.created_session_key]
        live_name = format_html('<span x-text="saved">{}</span>', account.name)
        page_view = ServiceAccountPage(account, viewer=self.request.user)  # ty: ignore[invalid-argument-type]
        page = page_view.context()
        context.update(
            just_created=just_created,
            new_key=session.pop("new_api_key", None),
            live_name=live_name,
            live_removing=format_html('<span x-text="{}"></span>', "removing"),
            key_form=ServiceAccountAPIKeyCreateForm(account=account, account_name=live_name),
            page_init={
                "url": reverse("api:service_account_update", args=[account.pk]),
                "csrfToken": get_token(self.request),
                "name": account.name,
                "active": account.is_active,
                "repositories": [
                    {"repo_id": row.repo_id, "reachable": row.reachable, "subscribers": row.subscribers}
                    for row in page["repository_rows"]
                ],
                "repositoryAddUrl": reverse("api:service_account_repository_add", args=[account.pk]),
                "repositoryRemoveUrl": reverse("api:service_account_repository_remove", args=[account.pk]),
                "subscriberAddUrl": reverse("api:service_account_subscriber_add", args=[account.pk]),
                "subscriberRemoveUrl": reverse("api:service_account_subscriber_remove", args=[account.pk]),
                "modelUrl": reverse("api:service_account_model_update", args=[account.pk]),
                "model": page_view.default_model,
                "thinkingLevel": account.default_agent_thinking_level,
                "cantRun": account.default_model_failing_since is not None,
            },
            **page,
        )
        return context

    def get_breadcrumbs(self):
        return [
            {"label": gettext("Users"), "url": reverse("user_list")},
            {"label": self.object.name, "url": None, "rename_event": "service-account-renamed"},
        ]


class ScheduleListView(LoginRequiredMixin, ListView):
    """The schedules page. It lives here, not in ``schedules``, because each row's strip reads run envelopes."""

    template_name = "dashboard/schedule_list.html"
    context_object_name = "schedules"
    paginate_by = 25

    @cached_property
    def board(self) -> ScheduleBoard:
        return ScheduleBoard(self.request.user)  # ty: ignore[invalid-argument-type]

    def get_queryset(self):
        return self.board.queryset()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        rows = self.board.rows(list(context["schedules"]))
        shown = {firing.outcome.key for row in rows for firing in row.firings if firing}
        return {
            **context,
            "rows": rows,
            "shows_done": DONE.key in shown,
            "shows_stopped": STOPPED.key in shown,
            "counts": self.board.counts(),
            "countdown_formats": countdown_formats(),
            "schedule_templates": ScheduleTemplate.picker_payload(),
        }


class ScheduleDetailView(ScheduleUpdateView):
    """A schedule's page: its form, and its state and runs as the schedule list shows them."""

    @cached_property
    def board(self) -> ScheduleBoard:
        return ScheduleBoard(self.request.user)  # ty: ignore[invalid-argument-type]

    def get_queryset(self):
        return self.board.queryset().select_related("source_template")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        schedule = self.object
        [row] = self.board.rows([schedule])  # ty: ignore[invalid-argument-type]
        is_fired = row.state == "fired"
        context.update(
            row=row,
            recent_firings=[firing for firing in reversed(row.firings) if firing is not None][:RECENT_FIRINGS],
            firings_count=self.board.firings_count(schedule),  # ty: ignore[invalid-argument-type]
            is_fired=is_fired,
        )
        if is_fired:
            context["ran"] = row.slot_text
        return context
