from __future__ import annotations

from typing import TYPE_CHECKING

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from django_extensions.db.models import TimeStampedModel

from core.models import EncryptedJSONFieldDescriptor
from mcp_connectors.constants import MCP_NAME_RE
from mcp_connectors.icons import ServerIcon, resolve_icon
from mcp_connectors.validators import validate_http_url

if TYPE_CHECKING:
    from accounts.models import User

_UNSET = object()


class MCPServerStatus(models.TextChoices):
    ACTIVE = "active", _("Active")
    ON_DEMAND = "on-demand", _("On-demand")
    DISABLED = "disabled", _("Disabled")

    @property
    def tone(self) -> str:
        """The ``status-dot-*`` / ``status-badge-*`` colour this status shows in."""
        return {"active": "success", "on-demand": "running", "disabled": "pending"}[self.value]


class MCPServerQuerySet(models.QuerySet):
    """Scoping helpers shared by views and runtime. GLOBAL rows are admin-managed
    and visible to everyone; USER rows are owned by one user and load only in that
    user's runs.

    Authorization failures deliberately signal differently by scope: a forbidden
    GLOBAL row raises ``PermissionDenied`` (its existence is not secret), while a
    non-owned USER row raises ``Http404`` (so one member cannot probe for the
    existence of another's personal servers). A service account's personal server
    is admin-managed, like a global one, so refusing it is a ``PermissionDenied`` too."""

    def global_servers(self):
        # Scope alone is authoritative — a global server may have any ``Source``.
        return self.filter(scope=MCPServer.Visibility.GLOBAL)

    def user_servers(self, user):
        return self.filter(scope=MCPServer.Visibility.USER, user=user).order_by("name")

    def global_or_owned_by(self, user):
        """The servers in ``user``'s own set: every global server and ``user``'s personal ones."""
        return self.filter(Q(scope=MCPServer.Visibility.GLOBAL) | Q(scope=MCPServer.Visibility.USER, user=user))

    def viewable_by(self, user):
        """What ``user`` may open: an admin, every server; a member, their own set."""
        return self if user.is_admin else self.global_or_owned_by(user)

    def scope_counts(self) -> dict[str, int]:
        counts = self.aggregate(
            global_count=Count("pk", filter=Q(scope=MCPServer.Visibility.GLOBAL)),
            personal_count=Count("pk", filter=Q(scope=MCPServer.Visibility.USER)),
        )
        global_count, personal_count = counts["global_count"], counts["personal_count"]
        return {"all": global_count + personal_count, "global": global_count, "personal": personal_count}

    def _get_if(self, user, pk, allowed):
        server = get_object_or_404(self.select_related("user"), pk=pk)
        if allowed(server, user):
            return server
        if server.is_user_scoped and server.service_account is None:
            raise Http404("Not found")
        raise PermissionDenied("Admin required")

    def scoped_get(self, user, pk):
        """Fetch ``pk`` for an EDIT (``MCPServer.editable_by``). Admins may edit a service account's
        personal server, but may NOT edit a person's — only manage it (see ``manageable_get``)."""
        return self._get_if(user, pk, MCPServer.editable_by)

    def manageable_get(self, user, pk):
        """Fetch ``pk`` for a MANAGE action: enable/disable, delete, refresh (``MCPServer.manageable_by``)."""
        return self._get_if(user, pk, MCPServer.manageable_by)

    def viewable_get(self, user, pk):
        """Fetch ``pk`` for READING (``viewable_by``). A global server is everyone's, so a refusal is a 404, but a
        service account's server is admin-managed, so a member refused it gets a ``PermissionDenied``."""
        return self._get_if(user, pk, lambda server, user: not server.is_user_scoped or server.manageable_by(user))


class MCPServer(TimeStampedModel):
    """An outbound MCP server connection. Source of truth for the MCP servers
    loaded at runtime (via ``mcp_connectors.services.build_runtime_servers``). A
    legacy ``MCP_SERVERS_CONFIG_FILE`` JSON config, if set, is imported once by
    the 0002 migration and ignored thereafter."""

    class Source(models.TextChoices):
        BUILTIN = "builtin", pgettext_lazy("server", "Built-in")
        CUSTOM = "custom", _("Custom")

    class Transport(models.TextChoices):
        HTTP = "http", _("HTTP (streamable)")
        SSE = "sse", _("SSE")

    class FilterMode(models.TextChoices):
        NONE = "none", pgettext_lazy("tool filter", "None")
        ALLOW = "allow", _("Allow only listed tools")
        BLOCK = "block", _("Block listed tools")

    class HeaderMode(models.TextChoices):
        # Modes for entries in the JSON ``headers`` list (not a DB field): LITERAL stores the
        # value verbatim; ENV_REF stores an env-var name resolved at runtime. Single source of
        # truth for the mode strings shared by the form, services, and views.
        LITERAL = "literal", _("literal")
        ENV_REF = "env_ref", _("env_ref")

    class Visibility(models.TextChoices):
        GLOBAL = "global", _("Global")
        USER = "user", _("User")

    Status = MCPServerStatus

    name = models.SlugField(_("name"), max_length=80, validators=[RegexValidator(regex=MCP_NAME_RE)])
    description = models.CharField(_("description"), max_length=1024, blank=True, default="")
    source = models.CharField(_("source"), max_length=10, choices=Source.choices, default=Source.CUSTOM)
    scope = models.CharField(_("scope"), max_length=10, choices=Visibility.choices, default=Visibility.GLOBAL)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True, related_name="owned_mcp_servers"
    )
    transport = models.CharField(_("transport"), max_length=10, choices=Transport.choices)
    # CharField, not URLField (varchar(200) either way): URLValidator rejects internal hosts —
    # single-label names and underscores, e.g. a Docker service like ``mcp_rt`` — that MCP servers
    # use on the internal network. Validated by validate_http_url on the form / full_clean path;
    # see its docstring for the full rationale.
    url = models.CharField(_("URL"), max_length=200, validators=[validate_http_url])
    _headers_encrypted = models.TextField(blank=True, null=True, editable=False)  # noqa: DJ001
    headers = EncryptedJSONFieldDescriptor("headers")
    tool_filter_mode = models.CharField(
        _("tool filter mode"), max_length=10, choices=FilterMode.choices, default=FilterMode.NONE
    )
    tool_filter_items = models.JSONField(_("tool filter items"), default=list, blank=True)
    status = models.CharField(_("status"), max_length=10, choices=Status.choices, default=Status.ACTIVE)
    discovered_tools = models.JSONField(_("discovered tools"), default=list, blank=True, editable=False)
    icon = models.TextField(_("icon"), blank=True, default="", editable=False)
    tools_synced_at = models.DateTimeField(_("tools synced at"), null=True, blank=True, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="mcp_servers"
    )

    objects = MCPServerQuerySet.as_manager()

    class Meta:
        ordering = ["name"]
        constraints = [
            # Empty items with allow/block silently inverts the admin's intent
            # (allow-nothing / block-nothing); reject at the DB layer.
            models.CheckConstraint(
                condition=models.Q(tool_filter_mode="none") | ~models.Q(tool_filter_items=[]),
                name="mcp_tool_filter_items_required_when_mode_set",
            ),
            models.UniqueConstraint(fields=["name"], condition=models.Q(scope="global"), name="mcp_global_name_unique"),
            models.UniqueConstraint(
                fields=["user", "name"], condition=models.Q(scope="user"), name="mcp_user_name_unique"
            ),
            models.CheckConstraint(
                condition=(
                    (models.Q(scope="user") & models.Q(user__isnull=False))
                    | (models.Q(scope="global") & models.Q(user__isnull=True))
                ),
                name="mcp_scope_user_shape",
            ),
            models.CheckConstraint(
                condition=~(models.Q(source="builtin") & models.Q(scope="user")), name="mcp_builtin_is_global"
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=MCPServerStatus.values), name="mcp_server_status_valid"
            ),
        ]

    def __init__(self, *args, **kwargs) -> None:
        # Mirror SandboxEnvironment: route ``headers`` through the descriptor so
        # ``Manager.create(headers=...)`` works on instantiation.
        headers_value = kwargs.pop("headers", _UNSET)
        super().__init__(*args, **kwargs)
        if headers_value is not _UNSET:
            self.headers = headers_value

    def __str__(self) -> str:
        return self.name

    def save(self, *args, **kwargs) -> None:
        # Backstops clean_name's rename guard so it holds for any caller, not just
        # MCPServerForm — name is used as a stable key (URLs, built-in seed lookup, tool-filter prefix).
        if self.pk is not None:
            original_name = type(self).objects.filter(pk=self.pk).values_list("name", flat=True).first()
            if original_name is not None and original_name != self.name:
                raise ValueError(
                    f"Cannot rename MCP server {original_name!r} to {self.name!r}; delete and re-create instead."
                )
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        # Backstops the view's source=CUSTOM queryset filter so this holds for any caller.
        if self.is_builtin():
            raise ValueError(f"Cannot delete built-in MCP server {self.name!r}.")
        return super().delete(*args, **kwargs)

    def is_builtin(self) -> bool:
        """Whether this row is a code-defined built-in (vs. an admin-created
        custom server). Built-in rows are seeded from ``mcp_connectors.seeds``,
        cannot be renamed or deleted, but are otherwise fully editable — this
        row is the source of truth for connection details (URL, headers,
        tool filter, status)."""
        return self.source == self.Source.BUILTIN

    @property
    def display_icon(self) -> ServerIcon:
        return resolve_icon(name=self.name, url=self.url, own_icon=self.icon)

    @property
    def is_user_scoped(self) -> bool:
        return self.scope == self.Visibility.USER

    @property
    def is_loadable(self) -> bool:
        """Whether the row participates at runtime at all — anything but ``disabled``.
        The single predicate behind ``deduped_pool_rows``' exclude, the list-page dimming,
        and health/shadow decoration."""
        return self.status != self.Status.DISABLED

    @property
    def is_default(self) -> bool:
        """Whether the row loads without an explicit opt-in — i.e. it is ``active``.
        ``on-demand`` rows are loadable but not default (a run must opt in)."""
        return self.status == self.Status.ACTIVE

    def is_shadowed_by(self, global_names) -> bool:
        """Whether this personal server is superseded at runtime by a global server
        of the same name. ``build_runtime_servers`` skips such rows (global wins) and
        the list page flags them 'Shadowed'. ``global_names`` is the set of existing
        global-server names."""
        return self.is_user_scoped and self.name in global_names

    @classmethod
    def shadowing_servers(cls) -> models.QuerySet[MCPServer]:
        """Loadable global servers: only these shadow a personal server of the same name at runtime."""
        return cls.objects.filter(scope=cls.Visibility.GLOBAL).exclude(status=cls.Status.DISABLED)

    @classmethod
    def shadowing_names(cls) -> frozenset[str]:
        return frozenset(cls.shadowing_servers().values_list("name", flat=True))

    def is_shadowed(self) -> bool:
        """``is_shadowed_by`` for one server, read from the database."""
        return self.is_user_scoped and self.shadowing_servers().filter(name=self.name).exists()

    def header_counts(self) -> dict[str, int]:
        """How many headers hold a stored value and how many name an env var; none when they can't be decrypted."""
        from core.encryption import DecryptionError

        try:
            rows = self.headers or []
        except DecryptionError:
            rows = []
        modes = [header.get("mode") for header in rows]
        return {"stored": modes.count(self.HeaderMode.LITERAL), "env": modes.count(self.HeaderMode.ENV_REF)}

    @property
    def service_account(self) -> User | None:
        """The service account whose personal server this is, or ``None`` for a person's or a global one."""
        owner = self.user if self.is_user_scoped else None
        return owner if owner is not None and owner.is_service_account else None

    def editable_by(self, user) -> bool:
        """GLOBAL → admins; USER → its owner only, or any admin when the owner is a service account."""
        if self.is_user_scoped:
            if self.user_id == user.id:
                return True
            return bool(user.is_admin) and self.service_account is not None
        return bool(user.is_admin)

    def manageable_by(self, user) -> bool:
        """GLOBAL → admins; USER → its owner or an admin."""
        if self.is_user_scoped:
            return self.user_id == user.id or bool(user.is_admin)
        return bool(user.is_admin)

    def details_visible_to(self, user) -> bool:
        """Who sees the URL, the headers and the switched-off tools: whoever may manage the server."""
        return self.manageable_by(user)
