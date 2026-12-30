from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Self

from django.contrib import messages
from django.core.paginator import Paginator
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.translation import gettext
from django.views import View
from django.views.decorators.vary import vary_on_headers
from django.views.generic import TemplateView

from codebase.clients.addresses import PlatformAddresses
from core.mixins import AdminRequiredMixin, Breadcrumb, BreadcrumbMixin
from core.utils import is_htmx
from plugins.forms import MarketplaceSourceForm
from plugins.manifest import PLUGIN_NAME_MAX_LENGTH, SafeText
from plugins.marketplace_entries import EntryOrigin
from plugins.marketplace_listing import Listing
from plugins.marketplaces import MarketplaceRefreshRequest, MarketplaceService
from plugins.models import Marketplace, MarketplaceChange
from plugins.pages import EntryRow, InstalledPlugins, MarketplaceNews
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.services import Fetch, FetchStatus, PluginService
from plugins.updates import RefreshSchedule
from plugins.views import EntryPlace, FetchResponses, PersonMixin

if TYPE_CHECKING:
    from plugins.marketplace_listing import Entry


class AdminMixin(AdminRequiredMixin, PersonMixin):
    """A view of the marketplaces, which only admins see."""

    @staticmethod
    def marketplace(pk: int) -> Marketplace:
        return get_object_or_404(Marketplace.objects.without_documents(), pk=pk)


class MarketplaceListView(AdminMixin, TemplateView):
    template_name = "plugins/marketplaces.html"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        marketplaces = list(Marketplace.objects.without_documents().with_plugins())
        attention = sum(marketplace.needs_attention for marketplace in marketplaces)
        rows = [(marketplace, InstalledPlugins(marketplace)) for marketplace in marketplaces]
        return super().get_context_data(rows=rows, attention=attention, **kwargs)


class MarketplaceAddView(BreadcrumbMixin, AdminMixin, TemplateView):
    """The source form, filled in with the repository ``?repository=`` names. A POST starts the fetch and answers where
    to follow it."""

    http_method_names = ["get", "post"]
    template_name = "plugins/marketplace_add.html"

    def get_breadcrumbs(self) -> list[Breadcrumb]:
        return [
            Breadcrumb(label=gettext("Plugins"), url=reverse("plugins:list")),
            Breadcrumb(label=gettext("Marketplaces"), url=reverse("plugins:marketplaces")),
            Breadcrumb(label=gettext("Add marketplace"), url=None),
        ]

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        form = MarketplaceSourceForm(initial={"repository": self.request.GET.get("repository", "")})
        platform_host = PlatformAddresses.connected().web.netloc
        return super().get_context_data(form=form, platform_host=platform_host, **kwargs)

    def post(self, request: HttpRequest) -> JsonResponse:
        form = MarketplaceSourceForm(request.POST)
        if not form.is_valid():
            return FetchResponses.invalid(form)
        try:
            fetch = MarketplaceService(self.person).start_add(form.source())
        except PluginRefusedError as refused:
            return FetchResponses.refused(refused.reason)
        return FetchResponses.started(fetch, "plugins:marketplace_fetch")


class MarketplaceFetchView(PersonMixin, View):
    """How an add is going, for the page that follows it. An admin demoted meanwhile is told so on that page."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, fetch_id: str) -> JsonResponse:
        if not self.person.is_admin:
            return JsonResponse({"status": "refused", "refusal": str(Reason.of(Code.NOT_ADMIN))}, status=403)
        state = Fetch(self.person.pk, fetch_id).read()
        match state:
            case {"status": FetchStatus.RUNNING}:
                return JsonResponse({"status": "running"})
            case {"status": FetchStatus.ADDED, "name": name}:
                url = reverse("plugins:marketplace_added", args=[fetch_id])
                return JsonResponse({"status": "done", "name": name, "url": url})
        refusal = FetchResponses.refusal(state, expired=Code.MARKETPLACE_INTERRUPTED)
        return JsonResponse({"status": "refused", "refusal": refusal})


class MarketplaceAddedView(AdminMixin, View):
    """Where a finished add lands: says so once, then opens the marketplace's page."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, fetch_id: str) -> HttpResponse:
        fetch = Fetch(self.person.pk, fetch_id)
        state = fetch.read()
        if state is None or state["status"] != FetchStatus.ADDED:
            return redirect("plugins:marketplaces")
        fetch.forget()
        marketplace = self.marketplace(state["marketplace_id"])
        messages.success(request, MarketplaceNews(marketplace).added(state.get("resumed", 0)))
        return redirect("plugins:marketplace", pk=marketplace.pk)


@dataclass(frozen=True)
class EntryRefusal:
    """Why DAIV refused a plugin from a marketplace, kept in the session for the marketplace's page to show once."""

    marketplace_id: int
    entry: str
    reason: Reason

    KEY: ClassVar[str] = "plugins:entry-refusal"

    def keep(self, request: HttpRequest) -> None:
        request.session[self.KEY] = [self.marketplace_id, self.entry, self.reason.as_dict()]

    @classmethod
    def take(cls, request: HttpRequest, marketplace_id: int) -> Self | None:
        """The refusal the page of ``marketplace_id`` has to show, which it shows once."""
        kept = request.session.get(cls.KEY)
        if kept is None or kept[0] != marketplace_id:
            return None
        del request.session[cls.KEY]
        _, entry, reason = kept
        return cls(marketplace_id, entry, Reason.from_dict(reason))

    @property
    def text(self) -> str:
        return self.reason.refusal

    @property
    def names_plugin(self) -> bool:
        """Whether the text says which plugin it is about."""
        return self.reason.code == Code.ENTRY_GONE


@method_decorator(vary_on_headers("HX-Request"), name="dispatch")
class MarketplaceView(BreadcrumbMixin, AdminMixin, TemplateView):
    """A marketplace's listing. An HTMX request gets the results alone, which hold no refusal: a search drops it."""

    http_method_names = ["get"]
    PAGE_SIZE = 50

    def get_template_names(self) -> list[str]:
        return ["plugins/_marketplace_results.html" if is_htmx(self.request) else "plugins/marketplace.html"]

    def get_breadcrumbs(self) -> list[Breadcrumb]:
        return [
            Breadcrumb(label=gettext("Plugins"), url=reverse("plugins:list")),
            Breadcrumb(label=gettext("Marketplaces"), url=reverse("plugins:marketplaces")),
            Breadcrumb(label=self.object.name, url=None),
        ]

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        self.object = get_object_or_404(Marketplace.objects.with_plugins(), pk=self.kwargs["pk"])
        listing = Listing(self.object.document)
        no_category = gettext("No category")
        query = self.request.GET.get("q", "").strip()
        category = self.request.GET.get("category", "")
        if category not in {key for key, _label, _count in listing.categories}:
            category = ""
        page = Paginator(listing.search(query, category), self.PAGE_SIZE).get_page(self.request.GET.get("page"))
        installed = InstalledPlugins(self.object)
        refusal = None if is_htmx(self.request) else EntryRefusal.take(self.request, self.object.pk)
        rows = [self._row(entry, listing, installed, refusal) for entry in page]
        is_refused_in_row = any(row.refusal for row in rows)
        return super().get_context_data(
            marketplace=self.object,
            listing=listing,
            installed=installed,
            rows=rows,
            refusal=refusal,
            refusal_data={"entry": refusal.entry if is_refused_in_row else "", "text": refusal.text}
            if refusal
            else None,
            categories=[(key, f"{label or no_category} ({count})") for key, label, count in listing.categories],
            current_q=query,
            current_category=category,
            page_obj=page,
            is_paginated=page.has_other_pages(),
            is_checking=MarketplaceRefreshRequest(self.object).is_running,
            schedule=RefreshSchedule(),
            **kwargs,
        )

    @staticmethod
    def _row(entry: Entry, listing: Listing, installed: InstalledPlugins, refusal: EntryRefusal | None) -> EntryRow:
        if listing.by_name.get(entry.name) is not entry:
            return EntryRow(entry, is_named=False)
        text = refusal.text if refusal and refusal.entry == entry.name else ""
        return EntryRow(entry, installed.by_entry.get(entry.name), refusal=text)


class MarketplaceReviewView(PersonMixin, View):
    """An entry's **Review**: starts the fetch and answers where to follow it, or in JSON why there is none, to someone
    who is no longer an admin too."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, pk: int) -> JsonResponse:
        # The page sends the marketplace's name, to tell its reader that this marketplace is gone.
        name = SafeText.clean(request.POST.get("name", ""), PLUGIN_NAME_MAX_LENGTH)
        origin = EntryOrigin(pk, name, SafeText.clean(request.POST.get("entry", ""), PLUGIN_NAME_MAX_LENGTH))
        try:
            fetch = PluginService(self.person).start_listed_review(origin)
        except PluginRefusedError as refused:
            status = 403 if refused.reason.code == Code.INSTALL_NOT_ADMIN else 400
            return JsonResponse({"refusal": refused.reason.refusal}, status=status)
        query = request.GET.copy()
        query["marketplace"], query["entry"] = str(pk), origin.entry
        return FetchResponses.started(fetch, place=EntryPlace.of(query))


class MarketplaceRefusedView(PersonMixin, View):
    """Where a refused review or install from a marketplace leads: the entry's row, or what is left to show once the
    marketplace, or the person's admin role, is gone."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, fetch_id: str) -> HttpResponse:
        state = Fetch(self.person.pk, fetch_id).read()
        reason = FetchResponses.reason(state)
        if not self.person.is_admin or reason.code == Code.INSTALL_NOT_ADMIN:
            messages.error(request, str(Reason.of(Code.INSTALL_NOT_ADMIN)))
            return redirect("plugins:list")
        origin = EntryOrigin.of(state)
        place = EntryPlace.of(request.GET, origin)
        if place is None:
            return redirect("plugins:marketplaces")
        if not Marketplace.objects.filter(pk=place.marketplace).exists():
            if origin is not None:
                reason = Reason.of(Code.MARKETPLACE_GONE, name=origin.marketplace)
            messages.error(request, reason.refusal)
            return redirect("plugins:marketplaces")
        EntryRefusal(int(place.marketplace), place.entry, reason).keep(request)
        return redirect(place.page_url)


class MarketplaceRefreshView(AdminMixin, View):
    """Checks a marketplace's source for a new listing. A GET says how that is going."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest, pk: int) -> JsonResponse:
        marketplace = self.marketplace(pk)
        refresh = MarketplaceRefreshRequest(marketplace)
        if refresh.is_running:
            return JsonResponse({"status": "running"})
        return FetchResponses.refreshed(
            reverse("plugins:marketplace_refreshed", args=[pk]), *MarketplaceNews(marketplace).refreshed(refresh)
        )

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        MarketplaceRefreshRequest(self.marketplace(pk)).start(self.person)
        return redirect(reverse("plugins:marketplace_refreshed", args=[pk], query=request.GET))


class MarketplaceRefreshedView(AdminMixin, View):
    """Where **Refresh** lands: says once how it ended, and opens the marketplace's page at the search it had."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        marketplace = self.marketplace(pk)
        refresh = MarketplaceRefreshRequest(marketplace)
        if not refresh.is_running:
            messages.add_message(request, *MarketplaceNews(marketplace).refreshed(refresh))
        return redirect(reverse("plugins:marketplace", args=[pk], query=request.GET))


class MarketplaceRemoveView(AdminMixin, View):
    http_method_names = ["post"]

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        marketplace = self.marketplace(pk)
        MarketplaceService.remove(marketplace)
        messages.success(request, MarketplaceNews(marketplace).removed)
        return redirect("plugins:marketplaces")


class MarketplaceChangesDismissView(AdminMixin, View):
    """**Dismiss** on the notice of what marketplaces changed: clears, for every admin, the changes the page held. The
    list then opens with the focus on its tab."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest) -> HttpResponse:
        ids = request.POST.get("changes", "").split(",")
        if not all(change.isascii() and change.isdecimal() for change in ids):
            return HttpResponseBadRequest("invalid changes")
        MarketplaceChange.objects.shown().filter(pk__in=ids).update(is_dismissed=True)
        return redirect(reverse("plugins:list", query=request.GET, fragment="installed-tab"))
