from __future__ import annotations

from typing import Any

from django.contrib import messages
from django.core.paginator import Paginator
from django.http import HttpRequest, HttpResponse, JsonResponse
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
from plugins.marketplace_listing import Listing
from plugins.marketplaces import MarketplaceRefreshRequest, MarketplaceService
from plugins.models import Marketplace
from plugins.pages import MarketplaceNews
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.services import Fetch, FetchStatus
from plugins.updates import RefreshSchedule
from plugins.views import FetchResponses, PersonMixin


class AdminMixin(AdminRequiredMixin, PersonMixin):
    """A view of the marketplaces, which only admins see."""

    @staticmethod
    def marketplace(pk: int) -> Marketplace:
        return get_object_or_404(Marketplace.objects.without_documents(), pk=pk)


class MarketplaceListView(AdminMixin, TemplateView):
    template_name = "plugins/marketplaces.html"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        marketplaces = list(Marketplace.objects.without_documents())
        attention = sum(marketplace.needs_attention for marketplace in marketplaces)
        return super().get_context_data(marketplaces=marketplaces, attention=attention, **kwargs)


class MarketplaceAddView(BreadcrumbMixin, AdminMixin, TemplateView):
    """The source form. A POST starts the fetch and answers where to follow it."""

    http_method_names = ["get", "post"]
    template_name = "plugins/marketplace_add.html"

    def get_breadcrumbs(self) -> list[Breadcrumb]:
        return [
            Breadcrumb(label=gettext("Plugins"), url=reverse("plugins:list")),
            Breadcrumb(label=gettext("Marketplaces"), url=reverse("plugins:marketplaces")),
            Breadcrumb(label=gettext("Add marketplace"), url=None),
        ]

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        platform_host = PlatformAddresses.connected().web.netloc
        return super().get_context_data(form=MarketplaceSourceForm(), platform_host=platform_host, **kwargs)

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
        messages.success(request, MarketplaceNews(marketplace).added)
        return redirect("plugins:marketplace", pk=marketplace.pk)


@method_decorator(vary_on_headers("HX-Request"), name="dispatch")
class MarketplaceView(BreadcrumbMixin, AdminMixin, TemplateView):
    """A marketplace's listing. An HTMX request gets the results alone."""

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
        self.object = get_object_or_404(Marketplace, pk=self.kwargs["pk"])
        listing = Listing(self.object.document)
        no_category = gettext("No category")
        query = self.request.GET.get("q", "").strip()
        category = self.request.GET.get("category", "")
        if category not in {key for key, _label, _count in listing.categories}:
            category = ""
        page = Paginator(listing.search(query, category), self.PAGE_SIZE).get_page(self.request.GET.get("page"))
        return super().get_context_data(
            marketplace=self.object,
            listing=listing,
            categories=[(key, f"{label or no_category} ({count})") for key, label, count in listing.categories],
            current_q=query,
            current_category=category,
            page_obj=page,
            is_paginated=page.has_other_pages(),
            is_checking=MarketplaceRefreshRequest(self.object).is_running,
            schedule=RefreshSchedule(),
            **kwargs,
        )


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
