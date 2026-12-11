from __future__ import annotations

import logging
import time
from urllib.parse import urlsplit

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.http import HttpResponseBadRequest, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import TemplateView

from asgiref.sync import async_to_sync
from django_filters.views import FilterView

from core.encryption import DecryptionError
from core.mixins import AdminRequiredMixin, Breadcrumb, BreadcrumbMixin
from mcp_connectors import services
from mcp_connectors.filters import MCPServerFilter
from mcp_connectors.forms import (
    MCPServerForm,
    MCPServerHeaderFormSet,
    build_headers_from_formset,
    build_tool_choices,
    name_problem,
)
from mcp_connectors.icons import resolve_icon
from mcp_connectors.listing import row_state, scope_counts, shadowing_names, summarize, top_owners
from mcp_connectors.models import MCPServer

logger = logging.getLogger("daiv.mcp_connectors")


def _decorate(servers, *, global_names=frozenset()):
    """Attach display-only health/exposed/filtered_out/shadowed attributes to each row.

    ``shadowed`` marks a personal server whose name collides with a global one:
    ``build_runtime_servers`` skips it at runtime (global wins), so the badge tells
    the owner it does not load — a condition the create-time guard can't catch when
    the global is added *after* the personal server."""
    for s in servers:
        s.health = services.server_health(s) if s.is_loadable else {"ok": True, "reason": None}
        s.exposed = services.exposed_tools(s)
        s.filtered_out = (
            len(s.discovered_tools) - len(s.exposed) if s.tool_filter_mode != MCPServer.FilterMode.NONE else 0
        )
        s.shadowed = s.is_shadowed_by(global_names)
    return servers


def _pin_nav_section(request, obj: MCPServer) -> None:
    """Highlight the global list's sidebar item for a global row. The edit/delete URLs
    are shared with the personal page and resolve to the personal section by default,
    so global rows borrow the global list's view name; no-op for user-scoped rows."""
    if obj.scope == MCPServer.Visibility.GLOBAL:
        request.nav_view_name = "mcp_connectors:global_list"


class MCPServerListView(LoginRequiredMixin, FilterView):
    """Every server the viewer may see, global and personal, in one filterable list."""

    filterset_class = MCPServerFilter
    template_name = "mcp_connectors/list.html"
    context_object_name = "servers"
    paginate_by = 20
    # Invalid URL params (e.g. ?owner=bogus) drop silently instead of blanking the list.
    strict = False

    def get_queryset(self):
        return MCPServer.objects.select_related("user")

    def get_context_data(self, **kwargs):
        user = self.request.user
        filterset = self.filterset
        names = shadowing_names()
        # Runs first so it fills the result cache the paginator then counts and slices.
        summary = summarize(filterset.qs, shadowing_names=names, viewer=user)
        ctx = super().get_context_data(**kwargs)
        for server in ctx["page_obj"].object_list:
            _decorate_row(server, user=user, shadowing_names=names)
        cleaned = filterset.form.cleaned_data if filterset.is_bound and filterset.form.is_valid() else {}
        selected_scope = cleaned.get("scope") or ""
        ctx.update(
            summary=summary,
            scope_counts=scope_counts(filterset.qs_without_scope),
            is_admin=user.is_admin,
            selected_scope=selected_scope,
            owner_label=_owner_label(filterset.owner_user, viewer=user),
            top_owners=top_owners(exclude=user) if user.is_admin else [],
            narrowed=bool((cleaned.get("q") or "").strip() or selected_scope or filterset.owner_user),
        )
        return ctx


class MCPServerGlobalListView(AdminRequiredMixin, TemplateView):
    """Admin-only management page for GLOBAL rows. A TemplateView, not a
    FilterView: the page is a union of two sections (custom + built-in), not a
    single filterable queryset."""

    template_name = "mcp_connectors/global_list.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        global_rows = list(MCPServer.objects.global_servers())
        ctx["global_custom_servers"] = _decorate([s for s in global_rows if not s.is_builtin()])
        ctx["global_builtin_servers"] = _decorate([s for s in global_rows if s.is_builtin()])
        return ctx


class MCPServerCreateView(BreadcrumbMixin, LoginRequiredMixin, View):
    """The server page, empty. An admin picks who the server is for; what a member adds is always theirs."""

    http_method_names = ["get", "post"]
    template_name = "mcp_connectors/server_page.html"
    default_scope = MCPServer.Visibility.USER

    def _scope(self) -> str:
        if not self.request.user.is_admin:
            return MCPServer.Visibility.USER
        data = self.request.POST if self.request.method == "POST" else self.request.GET
        requested = data.get("scope")
        return requested if requested in MCPServer.Visibility.values else self.default_scope

    @staticmethod
    def _formset(data=None, *, scope):
        return MCPServerHeaderFormSet(
            data, prefix="headers", form_kwargs={"literal_only": scope == MCPServer.Visibility.USER}
        )

    def get(self, request):
        scope = self._scope()
        return self._render(MCPServerForm(user=request.user, scope=scope), self._formset(scope=scope), scope=scope)

    def post(self, request):
        scope = self._scope()
        form = MCPServerForm(request.POST, user=request.user, scope=scope)
        formset = self._formset(request.POST, scope=scope)
        form_ok, formset_ok = form.is_valid(), formset.is_valid()
        if not (form_ok and formset_ok):
            return self._render(form, formset, scope=scope, status=400)
        obj = form.save(commit=False)
        obj.created_by = request.user
        obj.headers = build_headers_from_formset(formset, existing=None)
        obj.save()
        result = services.sync_discovered_tools(obj)
        messages.success(request, _("MCP server '%(name)s' created.") % {"name": obj.name})
        if not result.get("ok"):
            messages.warning(
                request,
                _("'%(name)s' was saved, but its tools couldn't be refreshed: %(error)s")
                % {"name": obj.name, "error": result.get("error") or _("unknown error")},
            )
        return redirect("mcp_connectors:detail", pk=obj.pk)

    def get_breadcrumbs(self) -> list[Breadcrumb]:
        return [
            Breadcrumb(label=_("MCP servers"), url=reverse("mcp_connectors:list")),
            Breadcrumb(label=_("New server"), url=None),
        ]

    def _render(self, form, formset, *, scope, status=200):
        can_pick_scope = self.request.user.is_admin
        if can_pick_scope:
            _offer_every_header_mode(formset)
        if form.is_bound:
            filter_mode = form["tool_filter_mode"].value() or MCPServer.FilterMode.NONE
            filter_items = form.fields["tool_filter_items"].to_python(form["tool_filter_items"].value())
        else:
            filter_mode, filter_items = MCPServer.FilterMode.NONE, []
        list_url = reverse("mcp_connectors:list")
        context = self.get_context_data(
            form=form,
            formset=formset,
            mode="create",
            page_mode="edit",
            scope=scope,
            can_pick_scope=can_pick_scope,
            cancel_url=f"{list_url}?scope=global" if scope == MCPServer.Visibility.GLOBAL else list_url,
            tool_choices=[],
            tool_filter_mode=filter_mode,
            tool_filter_items=filter_items,
            page_init={
                "scope": scope,
                "name": form["name"].value() or "",
                "status": form["status"].value() or MCPServer.Status.ACTIVE,
                "transport": form["transport"].value() or MCPServer.Transport.HTTP,
                "toolNames": [],
                "filterMode": filter_mode,
                "filterItems": filter_items,
            },
        )
        return render(self.request, self.template_name, context, status=status)


class MCPServerGlobalCreateView(AdminRequiredMixin, MCPServerCreateView):
    default_scope = MCPServer.Visibility.GLOBAL


class MCPServerNameCheckView(LoginRequiredMixin, View):
    """Whether a new server could take ``?name=``, checked as the create form checks it. A member always asks as
    "user", so the answer never covers another member's servers."""

    http_method_names = ["get"]

    def get(self, request):
        scope = request.GET.get("scope") if request.user.is_admin else MCPServer.Visibility.USER
        if scope not in MCPServer.Visibility.values:
            scope = MCPServer.Visibility.USER
        if problem := name_problem(request.GET.get("name", ""), scope=scope, user=request.user):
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
        self.object = MCPServer.objects.viewable_get(request.user, pk)
        _pin_nav_section(request, self.object)
        form = MCPServerForm(instance=self.object, user=request.user)
        if not self.object.editable_by(request.user):
            return self._render(form, None)
        initial, headers_locked = _existing_headers_for_formset(self.object)
        formset = MCPServerHeaderFormSet(initial=initial, prefix="headers", **self._formset_kwargs(self.object))
        return self._render(form, formset, headers_locked=headers_locked)

    def post(self, request, pk):
        obj = MCPServer.objects.scoped_get(request.user, pk)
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
            _pin_nav_section(request, self.object)
            return self._render(form, formset, status=400)
        saved = form.save(commit=False)
        saved.headers = build_headers_from_formset(formset, existing=existing_headers)
        saved.save()
        result = services.sync_discovered_tools(saved)
        messages.success(request, _("MCP server '%(name)s' updated.") % {"name": saved.name})
        if not result.get("ok"):
            messages.warning(
                request,
                _("'%(name)s' was saved, but its tools couldn't be refreshed: %(error)s")
                % {"name": saved.name, "error": result.get("error") or _("unknown error")},
            )
        return redirect("mcp_connectors:detail", pk=saved.pk)

    def get_breadcrumbs(self) -> list[Breadcrumb]:
        return [
            Breadcrumb(label=_("MCP servers"), url=reverse("mcp_connectors:list")),
            Breadcrumb(label=self.object.name, url=None),
        ]

    def _render(self, form, formset, *, headers_locked=False, status=200):
        obj, user = self.object, self.request.user
        can_edit, can_manage = obj.editable_by(user), obj.manageable_by(user)
        page_mode = "edit" if can_edit else "manage" if can_manage else "read"
        discovered = obj.discovered_tools or []
        if page_mode == "read":
            discovered, filter_mode, filter_items = services.exposed_tools(obj), MCPServer.FilterMode.NONE, []
        elif form.is_bound:
            filter_mode = form["tool_filter_mode"].value() or MCPServer.FilterMode.NONE
            filter_items = form.fields["tool_filter_items"].to_python(form["tool_filter_items"].value())
        else:
            filter_mode, filter_items = obj.tool_filter_mode, list(obj.tool_filter_items or [])
        if page_mode != "edit":
            still_editable = {"status"} if page_mode == "manage" else set()
            for name, field in form.fields.items():
                field.disabled = name not in still_editable
        tool_choices = _tool_rows(discovered, mode=filter_mode, items=filter_items)
        context = self.get_context_data(
            object=obj,
            form=form,
            formset=formset,
            mode="edit",
            page_mode=page_mode,
            tool_choices=tool_choices,
            tool_filter_mode=filter_mode,
            tool_filter_items=filter_items,
            shown_icon=obj.icon_for(user),
            health=_health(obj, reason_visible=can_edit),
            header_counts=_header_counts(obj),
            about=_about(obj, user),
            headers_locked=headers_locked,
            can_edit=can_edit,
            can_manage=can_manage,
            page_init={
                "scope": obj.scope,
                "status": form["status"].value() or MCPServer.Status.ACTIVE,
                "transport": form["transport"].value() or MCPServer.Transport.HTTP,
                "toolNames": [row["name"] for row in tool_choices],
                "filterMode": filter_mode,
                "filterItems": filter_items,
            },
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
            return redirect(reverse("mcp_connectors:global_list"))
        return None

    def get(self, request, pk):
        obj = MCPServer.objects.manageable_get(request.user, pk)
        if reject := self._reject_builtin(request, obj):
            return reject
        _pin_nav_section(request, obj)
        breadcrumbs = [
            Breadcrumb(label=_("MCP servers"), url=reverse("mcp_connectors:list")),
            Breadcrumb(label=obj.name, url=reverse("mcp_connectors:detail", args=[obj.pk])),
            Breadcrumb(label=_("Delete"), url=None),
        ]
        return render(request, "mcp_connectors/confirm_delete.html", {"object": obj, "breadcrumbs": breadcrumbs})

    def post(self, request, pk):
        obj = MCPServer.objects.manageable_get(request.user, pk)
        if reject := self._reject_builtin(request, obj):
            return reject
        name = obj.name
        obj.delete()
        messages.success(request, _("MCP server '%(name)s' deleted.") % {"name": name})
        return redirect("mcp_connectors:list")


class MCPServerStatusView(LoginRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request, pk):
        obj = MCPServer.objects.manageable_get(request.user, pk)
        status = request.POST.get("status")
        if status not in MCPServer.Status.values:
            return HttpResponseBadRequest("invalid status")
        obj.status = status
        obj.save(update_fields=["status", "modified"])
        return HttpResponseRedirect(_safe_next(request))


class MCPServerRefreshToolsView(LoginRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request, pk):
        obj = MCPServer.objects.manageable_get(request.user, pk)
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
        return HttpResponseRedirect(_safe_next(request))


class MCPServerTestView(LoginRequiredMixin, View):
    """Probe an MCP endpoint from the form's "Test connection" button.

    Login-required. The stored-secret borrow (matched by the ``name`` POST param
    against a saved row) follows the probe's scope: an admin's ``?scope=global``
    probe resolves secrets only from the GLOBAL row; any other probe only from the
    requester's OWN ``scope=user`` row (see ``_resolve_borrowable``). A
    ``mode=env_ref`` header in the probe payload is rejected for non-admins so an
    unsaved probe cannot read host env vars either. Every probe connects only to public addresses,
    as the runtime does for a personal server, so the endpoint cannot scan the internal network;
    only an admin's probe from a global server's form (``?scope=global``) is exempt."""

    http_method_names = ["post"]

    def post(self, request):
        try:
            transport = MCPServer._meta.get_field("transport").clean(request.POST.get("transport"), None)
            url = MCPServer._meta.get_field("url").clean(request.POST.get("url", "").strip(), None)
        except ValidationError as exc:
            return JsonResponse({"ok": False, "error": " ".join(exc.messages)}, status=400)
        formset = MCPServerHeaderFormSet(
            request.POST, prefix="headers", form_kwargs={"literal_only": not request.user.is_admin}
        )
        if not formset.is_valid():
            return JsonResponse({"ok": False, "error": "invalid headers"}, status=400)
        # Re-testing a saved server: the form blanks preserved literal values (see
        # _existing_headers_for_formset), so resolve them from the stored row here —
        # otherwise a blank "preserve existing" secret would probe without it and fail.
        existing_headers = None
        global_probe = request.user.is_admin and request.GET.get("scope") == MCPServer.Visibility.GLOBAL
        name = request.POST.get("name")
        if name:
            obj = self._resolve_borrowable(request.user, name, global_probe=global_probe)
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
                        {"ok": False, "error": "stored headers could not be decrypted; reset them before testing"},
                        status=400,
                    )
        headers = build_headers_from_formset(formset, existing=existing_headers)
        if not request.user.is_admin and any(h.get("mode") == MCPServer.HeaderMode.ENV_REF for h in headers):
            return JsonResponse({"ok": False, "error": "env_ref headers are not allowed"}, status=400)
        payload = {"transport": transport, "url": url, "headers": headers, "public_only": not global_probe}
        started = time.monotonic()
        result = async_to_sync(services.test_connection)(payload)
        if result.get("ok"):
            result["elapsed_ms"] = round((time.monotonic() - started) * 1000)
            icon = resolve_icon(name=name or "", url=url, own_icon=result.get("icon") or "")
            context = {"icon": icon, "size": "h-5 w-5"}
            result["icon_html"] = render_to_string("mcp_connectors/_server_icon.html", context)
        # Always 200: the probe ran and produced a structured answer. A failed probe
        # is a negative *result*, not a server error — returning 5xx would log as a
        # Django "Bad Gateway" (Sentry noise) and can be swallowed by a reverse proxy
        # before the JSON body reaches the browser. The client keys off ``result.ok``.
        return JsonResponse(result, status=200)

    @staticmethod
    def _resolve_borrowable(user, name, *, global_probe: bool):
        """The saved row whose stored secret this probe may borrow: the GLOBAL row named ``name`` for an admin's
        global probe, else only the requester's own user-scoped row of that name. A probe never borrows across
        scopes, so a personal server's URL never receives a global secret, and no one borrows another member's."""
        if global_probe:
            return MCPServer.objects.filter(name=name, scope=MCPServer.Visibility.GLOBAL).first()
        return MCPServer.objects.filter(name=name, scope=MCPServer.Visibility.USER, user=user).first()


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


def _safe_next(request) -> str:
    next_url = request.POST.get("next", "")
    if next_url.startswith("/") and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return next_url
    return reverse("mcp_connectors:list")


def _decorate_row(server, *, user, shadowing_names: frozenset[str]) -> None:
    server.details_visible = server.details_visible_to(user)
    server.can_manage = server.manageable_by(user)
    server.shown_icon = server.icon_for(user)
    server.state = row_state(server, shadowing_names=shadowing_names, show_reason=server.editable_by(user))
    server.tools_label = _tools_label(server, details_visible=server.details_visible)
    server.meta = _row_meta(server, details_visible=server.details_visible)


def _tools_label(server: MCPServer, *, details_visible: bool) -> str:
    """A viewer who can't see the details gets the count of active tools, never how many are switched off."""
    if server.tools_synced_at is None:
        return gettext("Not synced")
    on = len(services.exposed_tools(server))
    if details_visible and server.tool_filter_mode != MCPServer.FilterMode.NONE:
        return gettext("%(on)d of %(total)d") % {"on": on, "total": len(server.discovered_tools or [])}
    return ngettext("%(count)d tool", "%(count)d tools", on) % {"count": on}


def _row_meta(server: MCPServer, *, details_visible: bool) -> str:
    transport = server.transport.upper()
    if details_visible:
        parts = urlsplit(server.url)
        return f"{parts.netloc.rpartition('@')[2]}{parts.path.rstrip('/')} · {transport}"
    return f"{transport} · {server.description}" if server.description else transport


def _owner_label(owner, *, viewer) -> str:
    if owner is None:
        return gettext("Any owner")
    if owner.pk == viewer.pk:
        return gettext("Owner: you")
    return gettext("Owner: %(name)s") % {"name": owner.name or owner.email}


def _tool_rows(discovered: list[dict], *, mode: str, items: list[str]) -> list[dict]:
    """The Tools card's rows, each with whether its switch starts on under the ``mode``/``items`` filter."""
    rows = build_tool_choices(discovered, items)
    listed = set(items)
    for row in rows:
        row["on"] = mode == MCPServer.FilterMode.NONE or (row["name"] in listed) == (mode == MCPServer.FilterMode.ALLOW)
    return rows


def _health(obj: MCPServer, *, reason_visible: bool) -> dict:
    """A failure reason can name env vars and header names, so only an editor gets it (``reason_visible``)."""
    discovered = obj.discovered_tools or []
    exposed = services.exposed_tools(obj)
    health = services.server_health(obj)
    return {
        "ok": health["ok"],
        "reason": health["reason"] if reason_visible else None,
        "tools_total": len(discovered),
        "tools_on": len(exposed),
        "tools_off": len(discovered) - len(exposed),
    }


def _header_counts(obj: MCPServer) -> dict[str, int]:
    try:
        rows = obj.headers or []
    except DecryptionError:
        rows = []
    modes = [h.get("mode") for h in rows]
    return {"stored": modes.count(MCPServer.HeaderMode.LITERAL), "env": modes.count(MCPServer.HeaderMode.ENV_REF)}


def _about(obj: MCPServer, user) -> dict:
    about = {"created_by": obj.created_by, "created": obj.created, "shadowed_by": None}
    if obj.is_user_scoped:
        if obj.is_shadowed_by(shadowing_names()):
            about["shadowed_by"] = obj.name
        return about
    same_named = MCPServer.objects.filter(scope=MCPServer.Visibility.USER, name=obj.name)
    if obj.details_visible_to(user):
        about["replaced_count"] = same_named.count()
    else:
        about["replaces_own"] = same_named.filter(user=user).exists()
    return about
