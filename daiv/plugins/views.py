from __future__ import annotations

from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Any, Self, cast

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext, ngettext_lazy
from django.views import View
from django.views.generic import TemplateView

from django_filters.views import FilterView
from skills.views import SkillRawFileView

from accounts.owners import OwnerPicker
from codebase.clients.addresses import PlatformAddresses
from core.mixins import Breadcrumb, BreadcrumbMixin
from core.models import LoadStatus
from core.utils import safe_next
from plugins.filters import PluginFilter
from plugins.forms import HeldOptionsForm, PluginOptionsForm, PluginSourceForm
from plugins.manifest import Manifest
from plugins.marketplace_entries import EntryOrigin
from plugins.models import Marketplace, MarketplaceChange, Plugin
from plugins.pages import HeldBanner, MarketplaceChanges, SourceOrigin, UpdateNews, VersionPage
from plugins.platform import RecordedRepository
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.services import Fetch, FetchStatus, PluginService, ReviewToken
from plugins.skill_pages import PluginSkillPage, PluginSkillRows
from plugins.updates import HeldUpdate, RefreshRequest, RefreshSchedule
from plugins.user_config import UserConfig

if TYPE_CHECKING:
    from collections.abc import Mapping

    from django.forms import Form
    from django.http import QueryDict

    from accounts.models import User
    from core.file_viewer import FileSet
    from plugins.holds import UpdateHolds
    from plugins.models import Attention, PluginQuerySet, PluginScope
    from plugins.sources import ArchiveSource, GitSource


class PersonMixin(LoginRequiredMixin):
    request: HttpRequest

    @property
    def person(self) -> User:
        """Who is signed in, and what they see and own is what every view works on."""
        return cast("User", self.request.user)


@dataclass(frozen=True)
class EntryPlace:
    """Where in a marketplace's page a review started. It travels in the addresses of the review and the install, so
    that they lead back once DAIV has forgotten the fetch, and it only ever chooses where to go.

    Args:
        marketplace: The marketplace's id.
        entry: The entry's name.
        q: The search the page had.
        category: Its category.
        page: Its page of results.
    """

    marketplace: str
    entry: str
    q: str = ""
    category: str = ""
    page: str = ""

    @classmethod
    def of(cls, query: QueryDict, origin: EntryOrigin | None = None) -> Self | None:
        """The place ``query`` holds, or else the row of ``origin``; ``None`` outside a marketplace."""
        marketplace = query.get("marketplace", "")
        if marketplace.isascii() and marketplace.isdecimal() and query.get("entry"):
            return cls(**{field.name: query.get(field.name, "") for field in fields(cls)})
        return cls(str(origin.marketplace_id), origin.entry) if origin else None

    @property
    def query(self) -> dict[str, str]:
        return {field.name: value for field in fields(self) if (value := getattr(self, field.name))}

    @property
    def page_url(self) -> str:
        """The marketplace's page as it was."""
        search = {name: value for name, value in self.query.items() if name not in ("marketplace", "entry")}
        return reverse("plugins:marketplace", args=[self.marketplace], query=search)

    def refused_url(self, fetch_id: str) -> str:
        """Where the refusal of the fetch ``fetch_id`` leads."""
        return reverse("plugins:marketplace_refused", args=[fetch_id], query=self.query)


class FetchResponses:
    """What the views answer about a fetch."""

    @staticmethod
    def started(fetch: Fetch, status_view: str = "plugins:fetch", place: EntryPlace | None = None) -> JsonResponse:
        return JsonResponse({
            "source": fetch.source.label,
            "status_url": reverse(status_view, args=[fetch.id], query=place.query if place else None),
            "cancel_url": reverse("plugins:fetch_cancel", args=[fetch.id]),
        })

    @staticmethod
    def invalid(form: Form) -> JsonResponse:
        """The first problem of each field of a source form."""
        return JsonResponse({"errors": {name: errors[0] for name, errors in form.errors.items()}}, status=400)

    @staticmethod
    def refused(reason: Reason) -> JsonResponse:
        """Why no fetch started."""
        return JsonResponse({"refusal": str(reason)}, status=400)

    @staticmethod
    def refusal(state: Mapping[str, Any] | None, expired: Code = Code.REVIEW_EXPIRED) -> str:
        """Why the fetch leads back to the source form, in the reader's language: one without a refusal expired."""
        return str(FetchResponses.reason(state, expired))

    @staticmethod
    def reason(state: Mapping[str, Any] | None, expired: Code = Code.REVIEW_EXPIRED) -> Reason:
        if state is None or "reason" not in state:
            return Reason.of(expired)
        return Reason.from_dict(state["reason"])

    @staticmethod
    def refused_url(fetch: Fetch, place: EntryPlace | None = None) -> str:
        """The source form, filled in with the fetch's source and refusal; for a plugin from a marketplace, where that
        refusal shows."""
        if place is not None:
            return place.refused_url(fetch.id)
        return reverse("plugins:install", query={"fetch": fetch.id})

    @staticmethod
    def refreshed(url: str, level: int, message: str) -> JsonResponse:
        """How a refresh ended: ``url`` says it once more, for a page that can leave to it."""
        return JsonResponse({"status": "done", "url": url, "level": messages.DEFAULT_TAGS[level], "message": message})


class PluginListView(PersonMixin, FilterView):
    filterset_class = PluginFilter
    template_name = "plugins/list.html"
    paginate_by = 20
    strict = False

    PERSONAL_LABEL = ngettext_lazy("%(count)d personal plugin", "%(count)d personal plugins", "count")

    def get_queryset(self) -> PluginQuerySet:
        plugins = Plugin.objects.with_namesakes().select_related("user", "active_version", "held_version")
        return plugins.with_marketplace()

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        rows = [self._row(plugin) for plugin in context["object_list"]]
        owner = self.filterset.owner_user
        picker = OwnerPicker(self.person, owner, items="plugins", count_label=self.PERSONAL_LABEL)
        summary = self.object_list.summary_for(self.person)
        changes = MarketplaceChanges(MarketplaceChange.objects.shown() if self.person.is_admin else ())
        return context | {
            "rows": rows,
            "owner_picker": picker,
            "summary": summary,
            "statuses": LoadStatus,
            "changes": changes,
        }

    def _row(self, plugin: Plugin) -> tuple[Plugin, VersionPage, bool, Attention | None]:
        owned = plugin.is_owned_by(self.person)
        attention = plugin.attention if owned and not plugin.is_shadowed else None
        return plugin, VersionPage.of(plugin), owned, attention


class PluginInstallView(BreadcrumbMixin, PersonMixin, TemplateView):
    """The source form. A POST starts the review's fetch and answers where to follow it.

    With ``?fetch=<id>``, from a refused install, the form is filled in with that fetch's source and refusal.
    """

    http_method_names = ["get", "post"]
    template_name = "plugins/install.html"

    def get_breadcrumbs(self) -> list[Breadcrumb]:
        return [
            Breadcrumb(label=gettext("Plugins"), url=reverse("plugins:list")),
            Breadcrumb(label=gettext("Install plugin"), url=None),
        ]

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        source, scope, refusal = Fetch.NO_SOURCE, None, ""
        if fetch_id := self.request.GET.get("fetch"):
            state = Fetch(self.person.pk, fetch_id).read()
            if state:
                source, scope = Fetch.asked(state)
            refusal = FetchResponses.refusal(state)
        return super().get_context_data(
            form=PluginSourceForm.of(source, scope, for_admin=self.person.is_admin),
            platform_host=PlatformAddresses.connected().web.netloc,
            refusal=refusal,
            **kwargs,
        )

    def post(self, request: HttpRequest) -> JsonResponse:
        form = PluginSourceForm(request.POST, for_admin=self.person.is_admin)
        if not form.is_valid():
            return FetchResponses.invalid(form)
        try:
            fetch = PluginService(self.person).start_review(form.source(), form.chosen_scope())
        except PluginRefusedError as refused:
            return FetchResponses.refused(refused.reason)
        return FetchResponses.started(fetch)


class PluginReviewView(BreadcrumbMixin, PersonMixin, TemplateView):
    """What a finished fetch found. A POST, the page's **Install**, starts the second fetch and answers where to
    follow it."""

    http_method_names = ["get", "post"]
    template_name = "plugins/review.html"
    FORM_ID = "plugin-review-form"

    # The marketplace entry the shown review is of, and the page it started from.
    origin: EntryOrigin | None = None
    place: EntryPlace | None = None

    def get_breadcrumbs(self) -> list[Breadcrumb]:
        if self.origin is not None and self.place is not None:
            path = [
                Breadcrumb(label=gettext("Marketplaces"), url=reverse("plugins:marketplaces")),
                Breadcrumb(label=self.origin.marketplace, url=self.place.page_url),
            ]
        else:
            path = [Breadcrumb(label=gettext("Install plugin"), url=reverse("plugins:install"))]
        return [
            Breadcrumb(label=gettext("Plugins"), url=reverse("plugins:list")),
            *path,
            Breadcrumb(label=gettext("Review"), url=None),
        ]

    def get(self, request: HttpRequest, fetch_id: str) -> HttpResponse:
        fetch = Fetch(self.person.pk, fetch_id)
        state = fetch.read()
        self.origin = EntryOrigin.of(state)
        self.place = EntryPlace.of(request.GET, self.origin)
        if self.place is not None and not self.person.is_admin:
            raise PermissionDenied("Only admins can install plugins from marketplaces")
        if state is None or state["status"] != FetchStatus.REVIEWED:
            return redirect(FetchResponses.refused_url(fetch, self.place))
        source, scope = Fetch.asked(state)
        repository = RecordedRepository(**state["repository"]) if state.get("repository") else None
        manifest = Manifest.from_dict(state["manifest"])
        page = VersionPage(manifest, source, state["commit"], repository, state.get("blocked_hosts", ()))
        return self.render_to_response(
            self.get_context_data(
                page=page,
                form=PluginSourceForm.of(source, scope, for_admin=self.person.is_admin),
                form_id=self.FORM_ID,
                option_rows=self._options_form(manifest).rows(),
                plugin=Plugin(name=page.manifest.name, scope=scope),
                status=LoadStatus.ACTIVE,
                statuses=LoadStatus,
                token=state["token"],
                action=reverse("plugins:review", args=[fetch_id], query=self.place.query if self.place else None),
                cancel_url=self.place.page_url if self.place else reverse("plugins:list"),
                origin=self._source_origin(self.origin) if self.origin else None,
            )
        )

    @staticmethod
    def _source_origin(origin: EntryOrigin) -> SourceOrigin:
        asks = Marketplace.objects.asking_for_removals().filter(pk=origin.marketplace_id).exists()
        return SourceOrigin(origin.marketplace, origin.marketplace_id, asks_for_removals=asks)

    def post(self, request: HttpRequest, fetch_id: str) -> HttpResponse:
        status = request.POST.get("status")
        if status not in LoadStatus.values:
            return HttpResponseBadRequest("invalid status")
        token = request.POST.get("token", "")
        origin = ReviewToken.origin(self.person.pk, token)
        place = EntryPlace.of(request.GET, origin)
        if place is not None and not self.person.is_admin:
            reason = Reason.of(Code.INSTALL_NOT_ADMIN)
            return JsonResponse({"refusal": str(reason), "url": place.refused_url(fetch_id)}, status=403)
        try:
            state = Fetch(self.person.pk, fetch_id).read()
            if state is None or state["status"] != FetchStatus.REVIEWED:
                raise PluginRefusedError(Code.REVIEW_EXPIRED)
            options = self._options_form(Manifest.from_dict(state["manifest"]), request.POST)
            if not options.is_valid():
                return JsonResponse({"errors": options.field_errors()}, status=400)
            fetch = PluginService(self.person).start_install(token, LoadStatus(status), options.values())
        except PluginRefusedError as refused:
            source, scope = self._posted(request)
            fetch = Fetch.refuse(self.person.pk, source, refused.reason, scope, origin)
        return FetchResponses.started(fetch, place=place)

    def _options_form(self, manifest: Manifest, data: Mapping[str, Any] | None = None) -> PluginOptionsForm:
        return PluginOptionsForm(data, config=UserConfig(manifest.options), form_id=self.FORM_ID, needs_values=True)

    def _posted(self, request: HttpRequest) -> tuple[GitSource | ArchiveSource, PluginScope]:
        """What the review was of, only to fill in the source form again: the token no longer vouches for it."""
        form = PluginSourceForm(request.POST, for_admin=self.person.is_admin)
        try:
            source = form.source() if form.is_valid() else Fetch.NO_SOURCE
        except PluginRefusedError:
            source = Fetch.NO_SOURCE
        return source, form.chosen_scope()


class PluginFetchView(PersonMixin, View):
    """How a fetch is going, for the page that follows it."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, fetch_id: str) -> JsonResponse:
        fetch = Fetch(self.person.pk, fetch_id)
        state = fetch.read()
        place = EntryPlace.of(request.GET, EntryOrigin.of(state))
        match state:
            case {"status": FetchStatus.RUNNING}:
                return JsonResponse({"status": "running"})
            case {"status": FetchStatus.REVIEWED, "manifest": {"name": name}}:
                url = reverse("plugins:review", args=[fetch.id], query=place.query if place else None)
                return JsonResponse({"status": "done", "name": name, "url": url})
            case {"status": FetchStatus.INSTALLED}:
                return JsonResponse({"status": "done", "url": reverse("plugins:installed", args=[fetch.id])})
        return JsonResponse({
            "status": "refused",
            "refusal": FetchResponses.reason(state).refusal if place else FetchResponses.refusal(state),
            "url": FetchResponses.refused_url(fetch, place),
        })


class PluginFetchCancelView(PersonMixin, View):
    http_method_names = ["post"]

    def post(self, request: HttpRequest, fetch_id: str) -> HttpResponse:
        Fetch(self.person.pk, fetch_id).cancel()
        return HttpResponse(status=204)


class PluginInstalledView(PersonMixin, View):
    """Where a finished install lands: says so once, then opens the plugin's page."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, fetch_id: str) -> HttpResponse:
        fetch = Fetch(self.person.pk, fetch_id)
        state = fetch.read()
        if state is None or state["status"] != FetchStatus.INSTALLED:
            return redirect("plugins:list")
        fetch.forget()
        plugin = Plugin.objects.owned_get(self.person, state["plugin_id"])
        if plugin.status == LoadStatus.DISABLED:
            installed = gettext("Installed %(name)s. No run loads it while it’s disabled.")
        else:
            installed = gettext("Installed %(name)s. Runs that start from now on can use it.")
        messages.success(request, installed % {"name": plugin.name})
        return redirect("plugins:detail", pk=plugin.pk)


class PluginDetailView(BreadcrumbMixin, PersonMixin, TemplateView):
    """A plugin's page. A POST saves what its owner set on it: the plugin's status, its options, and the status of each
    MCP server the page showed, in a field named after the server. One with ``held`` releases that held update."""

    http_method_names = ["get", "post"]
    template_name = "plugins/detail.html"
    FORM_ID = "plugin-form"
    HELD_FORM_ID = "plugin-update-form"
    SERVER_PREFIX = "server-"

    def get_breadcrumbs(self) -> list[Breadcrumb]:
        return [
            Breadcrumb(label=gettext("Plugins"), url=reverse("plugins:list")),
            Breadcrumb(label=self.plugin.name, url=None),
        ]

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        self.plugin = Plugin.objects.visible_get(self.person, self.kwargs["pk"])
        page = VersionPage.of(self.plugin)
        owned = self.plugin.is_owned_by(self.person)
        holds = self.plugin.holds if owned and self.plugin.held_version else None
        defaults = {
            "status": self.plugin.status,
            "option_rows": self._options_form(self.plugin).rows() if owned else [],
            "server_statuses": {},
            "has_edits": False,
            "held": HeldBanner(self.plugin, holds, self._held_form(holds).rows()) if holds else None,
        }
        group = page.group(self.request.GET.get("parts", ""))
        rows = None
        if group is not None and group.kind.is_prompt:
            rows = PluginSkillRows(self.plugin, group.parts, self.person, self.request.GET.get("at", ""))
        taken_name = self.plugin.taken_name if owned else ""
        return super().get_context_data(
            plugin=self.plugin,
            page=page,
            origin=SourceOrigin.of(self.plugin, self.person),
            rename=MarketplaceChange.objects.latest_rename(self.plugin),
            taken_name=taken_name,
            taken_by=self.plugin.namesake(taken_name) if taken_name else None,
            owned=owned,
            form_id=self.FORM_ID,
            held_form_id=self.HELD_FORM_ID,
            is_checking=owned and RefreshRequest(self.plugin).is_running,
            schedule=RefreshSchedule(),
            server_prefix=self.SERVER_PREFIX,
            statuses=LoadStatus,
            current_group=group,
            skill_rows=rows,
            **defaults | kwargs,
        )

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        plugin = Plugin.objects.owned_get(self.person, pk)
        if "held" in request.POST:
            return self._release(plugin)
        status = request.POST.get("status")
        server_statuses = {
            name.removeprefix(self.SERVER_PREFIX): value
            for name, value in request.POST.items()
            if name.startswith(self.SERVER_PREFIX)
        }
        if not {status, *server_statuses.values()} <= set(LoadStatus.values):
            return HttpResponseBadRequest("invalid status")
        options = self._options_form(plugin, request.POST)
        if not options.is_valid():
            context = self.get_context_data(
                status=status, option_rows=options.rows(), server_statuses=server_statuses, has_edits=True
            )
            return self.render_to_response(context, status=400)
        chosen = {name: LoadStatus(value) for name, value in server_statuses.items()}
        old_name = plugin.name
        has_updated = PluginService.save_settings(plugin, LoadStatus(status), options.values(), chosen)
        messages.success(
            request, gettext("Saved %(name)s. Runs that start from now on use your changes.") % {"name": plugin.name}
        )
        if has_updated:
            messages.success(request, UpdateNews(plugin).updated(old_name))
        return self._reloaded()

    def _reloaded(self) -> HttpResponse:
        return redirect(reverse("plugins:detail", args=[self.kwargs["pk"]], query=self.request.GET))

    def _options_form(self, plugin: Plugin, data: Mapping[str, Any] | None = None) -> PluginOptionsForm:
        return PluginOptionsForm(data, config=plugin.user_config, form_id=self.FORM_ID)

    def _held_form(self, holds: UpdateHolds, data: Mapping[str, Any] | None = None) -> HeldOptionsForm:
        """The values the held update misses. Its owner may approve the update first and enter them later."""
        return HeldOptionsForm(
            data,
            config=UserConfig(holds.missing_options),
            form_id=self.HELD_FORM_ID,
            needs_values=not holds.needs_approval,
        )

    def _release(self, plugin: Plugin) -> HttpResponse:
        """Take the owner's approval and values for the held update they were shown."""
        released = None
        held = plugin.held_version
        if held is not None and str(held.pk) == self.request.POST["held"]:
            holds = plugin.holds
            form = self._held_form(holds, self.request.POST)
            if not form.is_valid():
                banner = HeldBanner(plugin, holds, form.rows())
                return self.render_to_response(self.get_context_data(held=banner), status=400)
            update = HeldUpdate(plugin.pk, held.pk)
            released = update.release(form.values(), approve="approve" in self.request.POST)
        if released is None:
            messages.warning(self.request, gettext("The update you were shown is no longer the one that waits."))
        elif released.held_version is None:
            messages.success(self.request, UpdateNews(released).updated(plugin.name))
        elif released.holds.awaits_approval:
            messages.warning(self.request, UpdateNews(released).held)
        else:
            messages.warning(self.request, UpdateNews(released).approved)
        return self._reloaded()


class RefreshOutcomeMixin(PersonMixin):
    def removed_by_refresh(self, pk: int) -> str:
        """What a toast says to an admin when plugin ``pk``, whose refresh somebody asked for, is gone since; empty
        while it is there, and for anyone else, to whom it answers as not found."""
        if not self.person.is_admin or Plugin.objects.filter(pk=pk).exists():
            return ""
        name = RefreshRequest.name_of_removed(pk)
        return gettext("Removed %(name)s.") % {"name": name} if name else ""


class PluginRefreshView(RefreshOutcomeMixin, View):
    """Checks a plugin's source for an update, for its owner. A GET says how that is going."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest, pk: int) -> JsonResponse:
        if removed := self.removed_by_refresh(pk):
            return FetchResponses.refreshed(reverse("plugins:refreshed", args=[pk]), messages.SUCCESS, removed)
        # The page asks every second, and only the last answer may need a manifest.
        plugins = Plugin.objects.defer("active_version__manifest_data", "held_version__manifest_data")
        plugin = plugins.owned_get(self.person, pk)
        refresh = RefreshRequest(plugin)
        if refresh.is_running:
            return JsonResponse({"status": "running"})
        return FetchResponses.refreshed(reverse("plugins:refreshed", args=[pk]), *UpdateNews(plugin).refreshed(refresh))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        plugin = Plugin.objects.owned_get(self.person, pk)
        if not plugin.has_refresh:
            return HttpResponseBadRequest("this plugin has no updates to look for")
        RefreshRequest(plugin).start(self.person)
        return redirect("plugins:refreshed", pk=pk)


class PluginRefreshedView(RefreshOutcomeMixin, View):
    """Where **Refresh** lands: says once how it ended, and opens the plugin's page, which follows one still going, or
    the list once the refresh removed the plugin."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        if removed := self.removed_by_refresh(pk):
            messages.success(request, removed)
            return redirect("plugins:list")
        plugin = Plugin.objects.owned_get(self.person, pk)
        refresh = RefreshRequest(plugin)
        if not refresh.is_running:
            messages.add_message(request, *UpdateNews(plugin).refreshed(refresh))
        return redirect("plugins:detail", pk=pk)


class PluginStatusView(PersonMixin, View):
    http_method_names = ["post"]

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        plugin = Plugin.objects.owned_get(self.person, pk)
        status = request.POST.get("status")
        if status not in LoadStatus.values:
            return HttpResponseBadRequest("invalid status")
        old_name = plugin.name
        has_updated = PluginService.save_settings(plugin, LoadStatus(status), plugin.user_config.values, {})
        messages.success(
            request,
            gettext("Set %(name)s to %(status)s.") % {"name": plugin.name, "status": plugin.get_status_display()},
        )
        if has_updated:
            messages.success(request, UpdateNews(plugin).updated(old_name))
        return redirect(safe_next(request, reverse("plugins:list")))


class PluginRemoveView(PersonMixin, View):
    http_method_names = ["post"]

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        plugin = Plugin.objects.owned_get(self.person, pk)
        PluginService(self.person).remove(plugin)
        messages.success(request, gettext("Removed %(name)s.") % {"name": plugin.name})
        return redirect("plugins:list")


class PluginSkillRawFileView(SkillRawFileView):
    """One image of a skill's folder, for its page to show. No other file has an address: none can be downloaded."""

    def _page(self, **address: Any) -> PluginSkillPage:
        return PluginSkillPage.of(cast("User", self.request.user), **address)

    def _is_served(self, files: FileSet, path: str) -> bool:
        return super()._is_served(files, path) and files.image_url(path) is not None
