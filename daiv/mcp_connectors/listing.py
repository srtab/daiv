from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from django.utils.text import capfirst
from django.utils.translation import gettext as _
from django.utils.translation import ngettext, ngettext_lazy, pgettext

from accounts.owners import OwnerPicker
from core.models import LoadStatus
from mcp_connectors.models import MCPServer
from mcp_connectors.services import exposed_tools, server_health

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from plugins.models import Plugin
    from plugins.pages import ServerHost, VersionPage

    from accounts.models import User

Bucket = Literal["active", "on-demand", "attention", "disabled"]


@dataclass(frozen=True)
class RowState:
    bucket: Bucket
    tone: str
    label: str


@dataclass(frozen=True)
class ServerRow:
    server: MCPServer
    can_manage: bool
    state: RowState
    tools_label: str
    meta: str


@dataclass(frozen=True)
class PluginServerRow:
    """One MCP server on its plugin's page. ``problem`` says why it can't load, to its plugin's owner."""

    server: MCPServer
    host: ServerHost
    status: LoadStatus
    tools_label: str
    can_load: bool
    problem: str


@dataclass(frozen=True)
class ListSummary:
    total: int
    active: int
    on_demand: int
    attention: int
    disabled: int


class ServerList:
    """The server list as ``viewer`` sees it: each row's state, tools label and meta line, the summary over the
    whole result, and the owner picker's labels."""

    PERSONAL_LABEL = ngettext_lazy("%(count)d personal server", "%(count)d personal servers", "count")

    def __init__(self, viewer: User):
        self.viewer = viewer
        self._healths: dict[int, dict[str, Any]] = {}

    @cached_property
    def shadowing_names(self) -> frozenset[str]:
        return MCPServer.shadowing_names()

    def _health(self, server: MCPServer) -> dict[str, Any]:
        """Its ``server_health``, read once for the summary and its row: it may look the server's host up."""
        if server.pk not in self._healths:
            self._healths[server.pk] = server_health(server)
        return self._healths[server.pk]

    def row_state(self, server: MCPServer, *, show_reason: bool) -> RowState:
        if not server.is_loadable:
            return RowState("disabled", MCPServer.Status.DISABLED.tone, _("Disabled"))
        if server.is_shadowed_by(self.shadowing_names):
            if server.plugin:
                label = pgettext("plugin", "Shadowed by global %(name)s") % {"name": server.plugin.name}
            else:
                label = _("Shadowed by global %(name)s") % {"name": server.name}
            return RowState("attention", "waiting", label)
        health = self._health(server)
        if not health["ok"]:
            if show_reason:
                label = capfirst(health["reason"])
            else:
                label = _("Can’t load") if server.is_from_plugin else _("Degraded")
            return RowState("attention", "failed", label)
        if server.is_default:
            return RowState("active", MCPServer.Status.ACTIVE.tone, _("Active"))
        return RowState("on-demand", MCPServer.Status.ON_DEMAND.tone, _("On-demand"))

    def summarize(self, servers: Iterable[MCPServer]) -> ListSummary:
        counts: Counter[str] = Counter()
        total = 0
        for server in servers:
            total += 1
            counts[self.row_state(server, show_reason=False).bucket] += 1
        return ListSummary(
            total=total,
            active=counts["active"],
            on_demand=counts["on-demand"],
            attention=counts["attention"],
            disabled=counts["disabled"],
        )

    def row(self, server: MCPServer) -> ServerRow:
        details_visible = server.details_visible_to(self.viewer)
        owned = server.plugin.is_owned_by(self.viewer) if server.plugin else server.editable_by(self.viewer)
        return ServerRow(
            server=server,
            can_manage=server.manageable_by(self.viewer),
            state=self.row_state(server, show_reason=owned),
            tools_label=self._tools_label(server, details_visible=details_visible),
            meta=self._meta(server, details_visible=details_visible),
        )

    def plugin_rows(self, plugin: Plugin, page: VersionPage, statuses: Mapping[str, str]) -> list[PluginServerRow]:
        """The servers of ``plugin``, in its order, with the ``statuses`` its owner chose but didn't get to save."""
        servers = {server.plugin_server: server for server in MCPServer.objects.filter(plugin=plugin)}
        owned = plugin.is_owned_by(self.viewer)
        rows = []
        for host in page.servers:
            if (server := servers.get(host.name)) is None:
                continue
            server.plugin = plugin
            health = self._health(server)
            rows.append(
                PluginServerRow(
                    server=server,
                    host=host,
                    status=LoadStatus(statuses.get(host.name, server.status)),
                    tools_label=self._tools_label(server, details_visible=server.details_visible_to(self.viewer)),
                    can_load=health["ok"],
                    problem=capfirst(health["reason"] or "") if owned else "",
                )
            )
        return rows

    @staticmethod
    def _tools_label(server: MCPServer, *, details_visible: bool) -> str:
        """A viewer who can't see the details gets the count of active tools, never how many are switched off."""
        if server.tools_synced_at is None:
            return _("Not synced")
        on = len(exposed_tools(server))
        if details_visible and server.tool_filter_mode != MCPServer.FilterMode.NONE:
            return _("%(on)d of %(total)d") % {"on": on, "total": len(server.discovered_tools or [])}
        return ngettext("%(count)d tool", "%(count)d tools", on) % {"count": on}

    @staticmethod
    def _meta(server: MCPServer, *, details_visible: bool) -> str:
        transport = server.transport.upper()
        if server.is_from_plugin:
            host = server.plugin_connection.host
            return f"{host} · {transport}" if host else transport
        if details_visible:
            parts = urlsplit(server.url)
            return f"{parts.netloc.rpartition('@')[2]}{parts.path.rstrip('/')} · {transport}"
        return f"{transport} · {server.description}" if server.description else transport

    def owner_picker(self, owner: User | None) -> OwnerPicker:
        return OwnerPicker(self.viewer, owner, items="owned_mcp_servers", count_label=self.PERSONAL_LABEL)
