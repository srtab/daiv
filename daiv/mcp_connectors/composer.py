from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any

from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from mcp_connectors.selection import effective_selection, pool_from_rows
from mcp_connectors.services import deduped_pool_rows, exposed_tools, server_health

if TYPE_CHECKING:
    from collections.abc import Sequence

    from accounts.models import User
    from mcp_connectors.models import MCPServer


@dataclass(frozen=True)
class MenuRow:
    server: MCPServer
    available: bool
    can_manage: bool
    tools_label: str


@dataclass(frozen=True)
class MenuGroup:
    label: str
    is_default: bool
    rows: list[MenuRow]


class ComposerServers:
    """The MCP servers a composer offers ``viewer``, from an already resolved pool (``deduped_pool_rows``): the rows
    its scripts read and the groups its menu shows.

    A viewer who can't manage a server learns the fact that it can't load, never the reason, which names a global
    server's environment variables, and sees the tools that load, with no sign that a filter switches others off.
    """

    def __init__(self, rows: Sequence[MCPServer], viewer: User | None):
        self.rows = rows
        self.viewer = viewer

    @classmethod
    def chat_context(cls, user, overrides: dict | None = None) -> dict[str, Any]:
        """Context for the chat composer's menu: its servers, plus the names ``overrides`` currently resolve to. Both
        read the *viewer's* pool in a single query, which is the pool ``create_chat_completion`` diffs their next turn
        against — resolving it twice would let an admin's status flip land between the two and hand the menu a catalog
        and a selection computed against different pools."""
        rows = deduped_pool_rows(getattr(user, "pk", None))
        return cls(rows, viewer=user).context(sorted(effective_selection(overrides or {}, pool_from_rows(rows))))

    @classmethod
    def form_context(cls, form) -> dict[str, Any]:
        """Context for the menu on a schedule form: the owner's pool and its selection, which the form's hidden
        ``mcp_servers`` input also carries as JSON."""
        selected = list(form["mcp_servers"].value() or [])
        return {**cls(form.mcp_rows, viewer=form.user).context(selected), "mcp_selected_json": json.dumps(selected)}

    def context(self, selected: list[str]) -> dict[str, Any]:
        """What ``_mcp_menu.html`` and its scripts read, with the servers named in ``selected`` on."""
        return {"mcp_server_rows": self.payload(), "mcp_server_groups": self.groups(), "mcp_servers_selected": selected}

    @cached_property
    def _loadable_names(self) -> frozenset[str]:
        return frozenset(server.name for server in self.rows if server_health(server)["ok"])

    def payload(self) -> list[dict[str, Any]]:
        """One JSON row per server, for ``mcp-selection.js`` and the transcript's tool rows."""
        return [
            {
                "name": server.name,
                "icon": server.icon,
                "available": server.name in self._loadable_names,
                "is_default": server.is_default,
                "synced": server.tools_synced_at is not None,
                "read_only_tools": sorted(
                    tool["name"] for tool in self._visible_tools(server) if tool.get("read_only") is True
                ),
            }
            for server in self.rows
        ]

    def groups(self) -> list[MenuGroup]:
        """The servers that load by default, then those a person opts into; a group with no server is left out."""
        groups = [
            MenuGroup(_("On by default"), is_default=True, rows=self._menu_rows(is_default=True)),
            MenuGroup(_("On demand"), is_default=False, rows=self._menu_rows(is_default=False)),
        ]
        return [group for group in groups if group.rows]

    def _menu_rows(self, *, is_default: bool) -> list[MenuRow]:
        rows = [
            MenuRow(
                server=server,
                available=server.name in self._loadable_names,
                can_manage=self._sees_details(server),
                tools_label=self._tools_label(server),
            )
            for server in self.rows
            if server.is_default == is_default
        ]
        return sorted(rows, key=lambda row: (not row.available, row.server.name))

    def _sees_details(self, server: MCPServer) -> bool:
        return self.viewer is not None and server.details_visible_to(self.viewer)

    def _visible_tools(self, server: MCPServer) -> list[dict[str, Any]]:
        return (server.discovered_tools or []) if self._sees_details(server) else exposed_tools(server)

    def _tools_label(self, server: MCPServer) -> str:
        if server.tools_synced_at is None:
            return _("Tools not synced yet")
        on, total = len(exposed_tools(server)), len(self._visible_tools(server))
        if on < total:
            return ngettext("%(on)d of %(total)d tool", "%(on)d of %(total)d tools", total) % {"on": on, "total": total}
        return ngettext("%(count)d tool", "%(count)d tools", on) % {"count": on}
