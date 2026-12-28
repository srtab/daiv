from __future__ import annotations

import logging
import time
from functools import cached_property
from typing import TYPE_CHECKING

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponseBadRequest, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import RedirectView

from asgiref.sync import async_to_sync
from django_filters.views import FilterView
from plugins.manifest import PartKind
from plugins.views import PluginDetailView

from accounts.models import User
from core.encryption import DecryptionError
from core.mixins import Breadcrumb, BreadcrumbMixin
from core.utils import safe_next
from mcp_connectors import services
from mcp_connectors.agent_rows import AgentRow
from mcp_connectors.filters import MCPServerFilter
from mcp_connectors.forms import MCPServerForm, MCPServerHeaderFormSet, build_headers_from_formset, name_problem
from mcp_connectors.icons import resolve_icon
from mcp_connectors.listing import ServerList
from mcp_connectors.models import MCPServer
from mcp_connectors.server_page import ServerPage

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

logger = logging.getLogger("daiv.mcp_connectors")


class MCPServerListView(LoginRequiredMixin, FilterView):
    """Every server the viewer may see, global and personal, in one filterable list."""

    filterset_class = MCPServerFilter
    template_name = "mcp_connectors/list.html"
    context_object_name = "servers"
    paginate_by = 20
    # Invalid URL params (e.g. ?owner=bogus) drop silently instead of blanking the list.
    strict = False

    def get_queryset(self):
        return MCPServer.objects.select_related("user").with_plugins()

    def get_context_data(self, **kwargs):
        user = self.request.user
        filterset = self.filterset
        rows = ServerList(user)  # ty: ignore[invalid-argument-type]
        # Every match is counted, so load only what a row's state reads; the page's rows load the rest.
        counted = filterset.qs.select_related(None).only(
            "name",
            "source",
            "scope",
            "status",
            "user",
            "transport",
            "url",
            "_headers_encrypted",
            "plugin",
            "plugin_server",
            "is_blocked",
        )
        summary = rows.summarize(counted)
        ctx = super().get_context_data(**kwargs)
        selected_scope = filterset.cleaned("scope")
        ctx.update(
            summary=summary,
            server_rows=[rows.row(server) for server in ctx["page_obj"].object_list],
            scope_counts=filterset.qs_without_scope.scope_counts(),
            is_admin=user.is_admin,  # ty: ignore[missing-attribute]
            selected_scope=selected_scope,
            owner_picker=rows.owner_picker(filterset.owner_user),
            narrowed=bool(filterset.cleaned("q").strip() or selected_scope or filterset.owner_user),
        )
        return ctx


class PluginPageView(PluginDetailView):
    """A plugin's page with its MCP servers and what its agents run on. The root URLconf serves it as
    ``plugins:detail``."""

    template_name = "mcp_connectors/plugin_page.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        group = context["current_group"]
        match group.kind if group is not None else None:
            case PartKind.MCP_SERVER:
                servers = ServerList(self.person)
                context["server_rows"] = servers.plugin_rows(self.plugin, context["page"], context["server_statuses"])
            case PartKind.AGENT:
                context["agents"] = {"parts": AgentRow.all_of(group.parts)}
        return context


class MCPServerCreateView(BreadcrumbMixin, LoginRequiredMixin, View):
    """The server page, empty. An admin picks who the server is for; what a member adds is always theirs.

    With ``?owner=<pk>``, from a service account's page, the owner is locked to that service account (admins only).
    """

    http_method_names = ["get", "post"]
    template_name = "mcp_connectors/server_page.html"

    @cached_property
    def owner(self) -> User | None:
        return _requested_owner(self.request)

    def _scope(self) -> str:
        if self.owner is not None:
            return MCPServer.Visibility.USER
        data = self.request.POST if self.request.method == "POST" else self.request.GET
        return _requested_scope(self.request.user, data.get("scope"))

    @staticmethod
    def _formset(data=None, *, scope):
        return MCPServerHeaderFormSet(
            data, prefix="headers", form_kwargs={"literal_only": scope == MCPServer.Visibility.USER}
        )

    def get(self, request):
        scope = self._scope()
        form = MCPServerForm(user=self.owner or request.user, scope=scope)
        return self._render(form, self._formset(scope=scope), scope=scope)

    def post(self, request):
        scope = self._scope()
        form = MCPServerForm(request.POST, user=self.owner or request.user, scope=scope)
        formset = self._formset(request.POST, scope=scope)
        form_ok, formset_ok = form.is_valid(), formset.is_valid()
        if not (form_ok and formset_ok):
            return self._render(form, formset, scope=scope, status=400)
        obj = form.save(commit=False)
        obj.created_by = request.user
        obj.headers = build_headers_from_formset(formset, existing=None)
        obj.save()
        _sync_tools_and_report(request, obj, _("MCP server '%(name)s' created."))
        return redirect("mcp_connectors:detail", pk=obj.pk)

    def get_breadcrumbs(self) -> list[Breadcrumb]:
        if self.owner is not None:
            return [
                Breadcrumb(label=_("Users"), url=reverse("user_list")),
                Breadcrumb(label=self.owner.name, url=reverse("service_account_detail", args=[self.owner.pk])),
                Breadcrumb(label=_("Add MCP server"), url=None),
            ]
        return [
            Breadcrumb(label=_("MCP servers"), url=reverse("mcp_connectors:list")),
            Breadcrumb(label=_("New server"), url=None),
        ]

    def _render(self, form, formset, *, scope, status=200):
        can_pick_scope = self.request.user.is_admin and self.owner is None  # ty: ignore[missing-attribute]
        if can_pick_scope:
            _offer_every_header_mode(formset)
        list_url = reverse("mcp_connectors:list")
        if self.owner is not None:
            self.request.nav_view_name = "user_list"  # ty: ignore[missing-attribute]
            cancel_url = reverse("service_account_detail", args=[self.owner.pk])
        elif scope == MCPServer.Visibility.GLOBAL:
            cancel_url = f"{list_url}?scope=global"
        else:
            cancel_url = list_url
        context = self.get_context_data(
            form=form,
            formset=formset,
            scope=scope,
            can_pick_scope=can_pick_scope,
            owner=self.owner,
            cancel_url=cancel_url,
            **ServerPage(self.request.user, scope=scope, owner=self.owner).context(form),  # ty: ignore[invalid-argument-type]
        )
        return render(self.request, self.template_name, context, status=status)


class MCPServerGlobalRedirectView(LoginRequiredMixin, RedirectView):
    """An old global page's URL (list or create), now that page opened for global servers."""

    def get_redirect_url(self, *args, **kwargs):
        return super().get_redirect_url(*args, **kwargs) + "?scope=global"  # ty: ignore[unsupported-operator]


class MCPServerNameCheckView(LoginRequiredMixin, View):
    """Whether a new server could take ``?name=``, checked as the create form checks it. A member always asks as
    "user", so the answer never covers another member's servers; an admin's ``?owner=`` asks among a service
    account's."""

    http_method_names = ["get"]

    def get(self, request):
        owner = _requested_owner(request)
        scope = (
            MCPServer.Visibility.USER if owner is not None else _requested_scope(request.user, request.GET.get("scope"))
        )
        if problem := name_problem(request.GET.get("name", ""), scope=scope, user=owner or request.user):
            return JsonResponse({"ok": False, "error": problem})
        return JsonResponse({"ok": True})


class MCPServerDetailView(BreadcrumbMixin, LoginRequiredMixin, View):
    """A server's own page: GET shows it to anyone who may view it, POST saves it for whoever may edit it."""

    http_method_names = ["get", "post"]
    template_name = "mcp_connectors/server_page.html"
    object: MCPServer

    @staticmethod
    def _formset_kwargs(obj):
        return {"form_kwargs": {"literal_only": obj.is_user_scoped}}

    def get(self, request, pk):
        self.object = MCPServer.objects.select_related("user", "created_by").viewable_get(request.user, pk)
        form = MCPServerForm(instance=self.object, user=request.user)
        if not self.object.editable_by(request.user):
            return self._render(form, None)
        initial, headers_locked = _existing_headers_for_formset(self.object)
        formset = MCPServerHeaderFormSet(initial=initial, prefix="headers", **self._formset_kwargs(self.object))
        return self._render(form, formset, headers_locked=headers_locked)

    def post(self, request, pk):
        obj = MCPServer.objects.scoped_get(request.user, pk)  # ty: ignore[missing-attribute]
        try:
            existing_headers = obj.headers or []
        except DecryptionError:
            # build_headers_from_formset would otherwise overwrite the unreadable ciphertext with [].
            messages.error(
                request,
                _(
                    "Cannot save '%(name)s': existing headers could not be decrypted. "
                    "Delete the server and re-create it, or rotate the encryption key back."
                )
                % {"name": obj.name},
            )
            return redirect("mcp_connectors:detail", pk=obj.pk)

        form = MCPServerForm(request.POST, instance=obj, user=request.user)
        formset = MCPServerHeaderFormSet(request.POST, prefix="headers", **self._formset_kwargs(obj))
        form_ok, formset_ok = form.is_valid(), formset.is_valid()
        if not (form_ok and formset_ok):
            # The form wrote the rejected values onto ``obj``: the page around it shows the stored ones.
            self.object = MCPServer.objects.get(pk=obj.pk)
            return self._render(form, formset, status=400)
        saved = form.save(commit=False)
        saved.headers = build_headers_from_formset(formset, existing=existing_headers)
        saved.save()
        _sync_tools_and_report(request, saved, _("MCP server '%(name)s' updated."))
        return redirect("mcp_connectors:detail", pk=saved.pk)

    def get_breadcrumbs(self) -> list[Breadcrumb]:
        return [
            Breadcrumb(label=_("MCP servers"), url=reverse("mcp_connectors:list")),
            Breadcrumb(label=self.object.name, url=None),
        ]

    def _render(self, form, formset, *, headers_locked=False, status=200):
        context = self.get_context_data(
            object=self.object,
            form=form,
            formset=formset,
            headers_locked=headers_locked,
            **ServerPage(self.request.user, self.object).context(form),  # ty: ignore[invalid-argument-type]
        )
        return render(self.request, self.template_name, context, status=status)


class MCPServerEditRedirectView(View):
    """The old edit URL. A 307, so an edit page still open on it posts its form to the server's page."""

    def dispatch(self, request, *args, pk: int, **kwargs):
        return redirect("mcp_connectors:detail", pk=pk, preserve_request=True)


class MCPServerDeleteView(LoginRequiredMixin, View):
    http_method_names = ["get", "post"]

    def _reject_builtin(self, request, obj):
        """Built-ins cannot be deleted (the model's ``delete()`` would raise);
        flash + redirect instead. Returns a response to short-circuit, else None."""
        if obj.is_builtin():
            messages.error(request, _("Built-in MCP servers cannot be deleted."))
            return redirect("mcp_connectors:detail", pk=obj.pk)
        return None

    def get(self, request, pk):
        obj = MCPServer.objects.manageable_get(request.user, pk)  # ty: ignore[missing-attribute]
        if reject := self._reject_builtin(request, obj):
            return reject
        breadcrumbs = [
            Breadcrumb(label=_("MCP servers"), url=reverse("mcp_connectors:list")),
            Breadcrumb(label=obj.name, url=reverse("mcp_connectors:detail", args=[obj.pk])),
            Breadcrumb(label=_("Delete"), url=None),
        ]
        return render(request, "mcp_connectors/confirm_delete.html", {"object": obj, "breadcrumbs": breadcrumbs})

    def post(self, request, pk):
        obj = MCPServer.objects.manageable_get(request.user, pk)  # ty: ignore[missing-attribute]
        if reject := self._reject_builtin(request, obj):
            return reject
        name = obj.name
        obj.delete()
        messages.success(request, _("MCP server '%(name)s' deleted.") % {"name": name})
        return redirect("mcp_connectors:list")


class MCPServerStatusView(LoginRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request, pk):
        obj = MCPServer.objects.manageable_get(request.user, pk)  # ty: ignore[missing-attribute]
        status = request.POST.get("status")
        if status not in MCPServer.Status.values:
            return HttpResponseBadRequest("invalid status")
        obj.status = status
        obj.save(update_fields=["status", "modified"])
        messages.success(
            request,
            _("MCP server '%(name)s' set to '%(status)s'.") % {"name": obj.name, "status": obj.get_status_display()},
        )
        return HttpResponseRedirect(safe_next(request, reverse("mcp_connectors:list")))


class MCPServerRefreshToolsView(LoginRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request, pk):
        obj = MCPServer.objects.manageable_get(request.user, pk)  # ty: ignore[missing-attribute]
        result = services.sync_discovered_tools(obj)
        if result.get("ok"):
            messages.success(
                request,
                _("Refreshed tools for '%(name)s' (%(count)d found).") % {"name": obj.name, "count": result["count"]},
            )
        else:
            messages.error(
                request,
                _("Could not refresh tools for '%(name)s': %(error)s")
                % {"name": obj.name, "error": result.get("error") or _("unknown error")},
            )
        return HttpResponseRedirect(safe_next(request, reverse("mcp_connectors:list")))


class MCPServerTestView(LoginRequiredMixin, View):
    """Probe an MCP endpoint from the form's "Test connection" button.

    Login-required. The stored-secret borrow (matched by the ``name`` POST param
    against a saved row) follows the probe's scope: an admin's ``?scope=global``
    probe resolves secrets only from the GLOBAL row; any other probe only from the
    requester's OWN ``scope=user`` row, or, for an admin's ``?owner=<pk>`` probe, from
    that service account's ``scope=user`` row (see ``_resolve_borrowable``); ``owner``
    is refused as on the create page (404 unless a service account, 403 unless admin). A
    ``mode=env_ref`` header in the probe payload is rejected for non-admins so an
    unsaved probe cannot read host env vars either. Every probe connects only to public addresses,
    as the runtime does for a personal server, so the endpoint cannot scan the internal network;
    only an admin's probe from a global server's form (``?scope=global``) is exempt."""

    http_method_names = ["post"]

    def post(self, request):
        owner = _requested_owner(request)
        try:
            transport = MCPServer._meta.get_field("transport").clean(request.POST.get("transport"), None)  # ty: ignore[missing-union-attribute]
            url = MCPServer._meta.get_field("url").clean(request.POST.get("url", "").strip(), None)  # ty: ignore[missing-union-attribute]
        except ValidationError as exc:
            return JsonResponse({"ok": False, "error": " ".join(exc.messages)}, status=400)
        formset = MCPServerHeaderFormSet(
            request.POST, prefix="headers", form_kwargs={"literal_only": not request.user.is_admin}
        )
        if not formset.is_valid():
            return JsonResponse({"ok": False, "error": gettext("invalid headers")}, status=400)
        # Re-testing a saved server: the form blanks preserved literal values (see
        # _existing_headers_for_formset), so resolve them from the stored row here —
        # otherwise a blank "preserve existing" secret would probe without it and fail.
        existing_headers = None
        global_probe = request.user.is_admin and request.GET.get("scope") == MCPServer.Visibility.GLOBAL
        name = request.POST.get("name")
        if name:
            obj = self._resolve_borrowable(request.user, name, global_probe=global_probe, owner=owner or request.user)
            if obj is not None:
                try:
                    existing_headers = obj.headers or []
                except DecryptionError:
                    # Refuse rather than probe without the secret: proceeding would
                    # send an unauthenticated request and misattribute the resulting
                    # failure to the remote server instead of the local key problem.
                    logger.warning(
                        "MCP test-connection: cannot borrow headers for '%s' (pk=%s); decryption failed",
                        obj.name,
                        obj.pk,
                    )
                    return JsonResponse(
                        {
                            "ok": False,
                            "error": gettext("stored headers could not be decrypted; reset them before testing"),
                        },
                        status=400,
                    )
        headers = build_headers_from_formset(formset, existing=existing_headers)
        if not request.user.is_admin and any(h.get("mode") == MCPServer.HeaderMode.ENV_REF for h in headers):
            return JsonResponse({"ok": False, "error": gettext("env_ref headers are not allowed")}, status=400)
        payload = {"transport": transport, "url": url, "headers": headers, "public_only": not global_probe}
        started = time.monotonic()
        result = async_to_sync(services.test_connection)(payload)
        if result.get("ok"):
            result["elapsed_ms"] = round((time.monotonic() - started) * 1000)
            icon = resolve_icon(name=name or "", url=url, own_icon=result.get("icon") or "")
            context = {"icon": icon, "size": "h-5 w-5"}
            result["icon_html"] = render_to_string("mcp_connectors/_server_icon.html", context).strip()
        # Always 200: the probe ran and produced a structured answer. A failed probe
        # is a negative *result*, not a server error — returning 5xx would log as a
        # Django "Bad Gateway" (Sentry noise) and can be swallowed by a reverse proxy
        # before the JSON body reaches the browser. The client keys off ``result.ok``.
        return JsonResponse(result, status=200)

    @staticmethod
    def _resolve_borrowable(user, name, *, global_probe: bool, owner):
        """The saved row whose stored secret this probe may borrow: the GLOBAL row named ``name`` for an admin's
        global probe, else ``owner``'s user-scoped row of that name, only when ``user`` may edit it (their own, or
        a service account's for an admin). A probe never borrows across scopes, so a personal server's URL never
        receives a global secret, and no one borrows another member's."""
        servers = MCPServer.objects.global_servers() if global_probe else MCPServer.objects.user_servers(owner)  # ty: ignore[missing-attribute]
        server = servers.select_related("user").filter(name=name).first()
        return server if server is not None and server.editable_by(user) else None


def _existing_headers_for_formset(obj: MCPServer) -> tuple[list[dict], bool]:
    """Return ``(initial, headers_locked)`` for the headers formset.

    Literal values are blanked: ``build_headers_from_formset`` treats blank
    on POST as "preserve existing". Each row carries a ``value_stored`` flag so
    ``MCPServerHeaderForm`` can advertise "a value is stored here" on the
    otherwise-empty input. ``headers_locked`` is True when the ciphertext can't
    be decoded — callers must refuse the POST so the recoverable ciphertext
    isn't overwritten with [].
    """
    try:
        rows = obj.headers or []
    except DecryptionError:
        logger.warning("Headers for MCP server %r could not be decrypted.", obj.name)
        return [], True
    out: list[dict] = []
    for h in rows:
        value = h.get("value", "")
        blanked = h.get("mode") == MCPServer.HeaderMode.LITERAL and bool(value)
        if blanked:
            value = ""
        out.append({
            "name": h.get("name", ""),
            "mode": h.get("mode", MCPServer.HeaderMode.LITERAL.value),
            "value": value,
            "value_stored": blanked,
        })
    return out, False


def _offer_every_header_mode(formset) -> None:
    """An admin switches the scope on the page, so each mode select offers env_ref; it stays invalid under Just me."""
    formset.form_kwargs = {**formset.form_kwargs, "literal_only": False}
    for form in formset.forms:
        form.fields["mode"].widget.choices = MCPServer.HeaderMode.choices


def _requested_owner(request) -> User | None:
    """The service account ``?owner=`` names, for a new server locked to it; None when no owner is named.

    Anything but a service account is a 404, and anyone but an admin gets a ``PermissionDenied``.
    """
    raw = request.GET.get("owner")
    if not raw:
        return None
    account = User.objects.service_accounts().filter(pk=int(raw)).first() if raw.isdecimal() else None
    if account is None:
        raise Http404("Not found")
    if not request.user.is_admin:
        raise PermissionDenied("Admin required")
    return account


def _requested_scope(user, requested: str | None) -> str:
    """The scope an admin asked for, when it names one; anything a member adds is personal."""
    if user.is_admin and requested in MCPServer.Visibility.values:
        return requested
    return MCPServer.Visibility.USER


def _sync_tools_and_report(request, obj: MCPServer, success_message: StrOrPromise) -> None:
    result = services.sync_discovered_tools(obj)
    messages.success(request, success_message % {"name": obj.name})
    if not result.get("ok"):
        messages.warning(
            request,
            _("'%(name)s' was saved, but its tools couldn't be refreshed: %(error)s")
            % {"name": obj.name, "error": result.get("error") or _("unknown error")},
        )
