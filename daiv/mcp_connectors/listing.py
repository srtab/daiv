from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from django.db.models import Count, Q
from django.utils.text import capfirst
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from accounts.models import User
from mcp_connectors.models import MCPServer
from mcp_connectors.services import exposed_tools, server_health

if TYPE_CHECKING:
    from collections.abc import Iterable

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
class ListSummary:
    total: int
    active: int
    on_demand: int
    attention: int
    disabled: int


class ServerList:
    """The server list as ``viewer`` sees it: each row's state, tools label and meta line, the summary over the
    whole result, and the owner picker's labels."""

    def __init__(self, viewer: User):
        self.viewer = viewer

    @cached_property
    def shadowing_names(self) -> frozenset[str]:
        return MCPServer.shadowing_names()

    def row_state(self, server: MCPServer, *, show_reason: bool) -> RowState:
        if not server.is_loadable:
            return RowState("disabled", MCPServer.Status.DISABLED.tone, _("Disabled"))
        if server.is_shadowed_by(self.shadowing_names):
            return RowState("attention", "waiting", _("Shadowed by global %(name)s") % {"name": server.name})
        health = server_health(server)
        if not health["ok"]:
            label = capfirst(health["reason"]) if show_reason else _("Degraded")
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
        can_manage = server.details_visible_to(self.viewer)
        return ServerRow(
            server=server,
            can_manage=can_manage,
            state=self.row_state(server, show_reason=server.editable_by(self.viewer)),
            tools_label=self._tools_label(server, details_visible=can_manage),
            meta=self._meta(server, details_visible=can_manage),
        )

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
        if details_visible:
            parts = urlsplit(server.url)
            return f"{parts.netloc.rpartition('@')[2]}{parts.path.rstrip('/')} · {transport}"
        return f"{transport} · {server.description}" if server.description else transport

    def owner_label(self, owner: User | None) -> str:
        if owner is None:
            return _("Any owner")
        if owner.pk == self.viewer.pk:
            return _("Owner: you")
        return _("Owner: %(name)s") % {"name": owner.name or owner.email}

    def top_owners(self, limit: int = 5) -> list[User]:
        """Other active members with personal servers, busiest first, each annotated with ``personal_count``."""
        personal = Q(owned_mcp_servers__scope=MCPServer.Visibility.USER)
        owners = (
            User.objects
            .filter(personal, is_active=True)
            .exclude(pk=self.viewer.pk)
            .annotate(personal_count=Count("owned_mcp_servers", filter=personal))
            .order_by("-personal_count", "name")
        )
        return list(owners[:limit])
