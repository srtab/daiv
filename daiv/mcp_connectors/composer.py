from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any

from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from plugins.mcp_servers import PluginMcpServer
from plugins.models import Plugin, PluginScope
from plugins.pages import VersionPage

from mcp_connectors.selection import effective_selection, pool_from_rows
from mcp_connectors.services import deduped_pool_rows, exposed_tools, server_health

if TYPE_CHECKING:
    from collections.abc import Sequence

    from accounts.models import User
    from mcp_connectors.models import MCPServer


@dataclass(frozen=True)
class ServerRow:
    server: MCPServer
    available: bool
    can_manage: bool
    tools_label: str

    @property
    def name(self) -> str:
        return self.server.name


@dataclass(frozen=True)
class PluginRow:
    """A plugin, with the MCP servers nested under it."""

    plugin: Plugin
    parts_line: str
    servers: list[ServerRow]

    available = True

    @property
    def has_problem(self) -> bool:
        return not all(server.available for server in self.servers)

    @property
    def name(self) -> str:
        return self.plugin.name

    @property
    def is_personal(self) -> bool:
        return self.plugin.scope == PluginScope.USER


@dataclass(frozen=True)
class MenuGroup:
    label: str
    is_default: bool
    rows: list[PluginRow | ServerRow]


class ComposerTools:
    """What a composer's **Tools** menu offers ``viewer``, from already resolved pools: the MCP servers of
    ``deduped_pool_rows`` and the plugins of ``PluginQuerySet.pool_for``. It holds the rows the page's scripts read and
    the groups the menu shows. A plugin none of whose parts loads is not in the menu, and a plugin's MCP servers are
    nested in its row.

    A viewer who can't manage a server learns the fact that it can't load, never the reason, which names a global
    server's environment variables, and sees the tools that load, with no sign that a filter switches others off.
    """

    def __init__(self, servers: Sequence[MCPServer], plugins: Sequence[Plugin], viewer: User | None):
        self.servers = servers
        self.plugins = plugins
        self.viewer = viewer

    @classmethod
    def chat_context(
        cls, user, mcp_overrides: dict | None = None, plugin_overrides: dict | None = None
    ) -> dict[str, Any]:
        """Context for the chat composer's menu: its servers and plugins, plus the names the overrides currently resolve
        to. Each catalog and its selection read the *viewer's* pool in a single query, which is the pool
        ``create_chat_completion`` diffs their next turn against — resolving it twice would let an admin's status flip
        land between the two and hand the menu a catalog and a selection computed against different pools."""
        user_id = getattr(user, "pk", None)
        plugins = list(Plugin.objects.pool_for(user_id))
        servers = deduped_pool_rows(user_id, plugins=plugins)
        return cls(servers, plugins, viewer=user).context(
            sorted(effective_selection(mcp_overrides or {}, pool_from_rows(servers))),
            sorted(effective_selection(plugin_overrides or {}, plugins)),
        )

    @classmethod
    def form_context(cls, form) -> dict[str, Any]:
        """Context for the menu on a schedule form: the owner's pools and their selections, which the form's hidden
        ``mcp_servers`` and ``plugins`` inputs also carry as JSON."""
        servers, plugins = form["mcp_servers"].value(), form["plugins"].value()
        return {
            **cls(form.mcp_rows, form.plugin_pool, viewer=form.user).context(
                [name for name, on in servers.items() if on], [name for name, on in plugins.items() if on]
            ),
            "mcp_switches_json": json.dumps(servers),
            "plugin_switches_json": json.dumps(plugins),
        }

    def context(self, servers_on: list[str], plugins_on: list[str]) -> dict[str, Any]:
        """What ``_tools_menu.html`` and its scripts read, with the named servers and plugins on."""
        groups = self.groups()
        return {
            "mcp_server_rows": self.server_payload(),
            "mcp_servers_selected": servers_on,
            "plugin_rows": self.plugin_payload(),
            "plugins_selected": plugins_on,
            "tools_groups": groups,
            "tools_count": sum(len(group.rows) for group in groups),
        }

    @cached_property
    def _loadable_names(self) -> frozenset[str]:
        return frozenset(server.name for server in self.servers if server_health(server)["ok"])

    @cached_property
    def _parts_lines(self) -> dict[str, str]:
        """What each plugin loads, by its name; empty for one that loads nothing."""
        return {
            plugin.name: VersionPage.of(plugin).loads_line({server.plugin_server for server in self._nested(plugin)})
            for plugin in self.plugins
        }

    def _nested(self, plugin: Plugin) -> list[MCPServer]:
        return [server for server in self.servers if server.plugin_id == plugin.pk]

    def plugin_payload(self) -> list[dict[str, Any]]:
        """One JSON row per plugin, for ``tools-menu.js``, with those the menu leaves out as not ``available``."""
        return [
            {"name": plugin.name, "available": bool(self._parts_lines[plugin.name]), "is_default": plugin.is_default}
            for plugin in self.plugins
        ]

    def server_payload(self) -> list[dict[str, Any]]:
        """One JSON row per server, for ``tools-menu.js`` and the transcript's tool rows."""
        return [
            {
                "name": server.name,
                "label": server.label,
                "plugin": server.plugin.name if server.plugin else "",
                "tool_prefix": server.tool_prefix,
                "icon": server.icon,
                "available": server.name in self._loadable_names,
                "is_default": server.is_default,
                "synced": server.tools_synced_at is not None,
                "read_only_tools": sorted(
                    PluginMcpServer.tool_name_part(tool["name"]) if server.plugin else tool["name"]
                    for tool in self._visible_tools(server)
                    if tool.get("read_only") is True
                ),
            }
            for server in self.servers
        ]

    def groups(self) -> list[MenuGroup]:
        """The rows that are on by default, then those a person opts into; an empty group is left out."""
        groups = [
            MenuGroup(_("On by default"), is_default=True, rows=self._menu_rows(is_default=True)),
            MenuGroup(_("On demand"), is_default=False, rows=self._menu_rows(is_default=False)),
        ]
        return [group for group in groups if group.rows]

    def _menu_rows(self, *, is_default: bool) -> list[PluginRow | ServerRow]:
        plugins = [
            PluginRow(plugin, parts_line, self._nested_rows(plugin))
            for plugin in self.plugins
            if plugin.is_default == is_default and (parts_line := self._parts_lines[plugin.name])
        ]
        servers = [
            ServerRow(
                server=server,
                available=server.name in self._loadable_names,
                can_manage=self._sees_details(server),
                tools_label=self._tools_label(server),
            )
            for server in self.servers
            if server.is_default == is_default and not server.is_from_plugin
        ]
        return sorted([*plugins, *servers], key=lambda row: (not row.available, row.name))

    def _nested_rows(self, plugin: Plugin) -> list[ServerRow]:
        rows = [
            ServerRow(
                server=server,
                available=server.name in self._loadable_names,
                can_manage=self._owns(plugin),
                tools_label=self._nested_label(server),
            )
            for server in self._nested(plugin)
        ]
        return sorted(rows, key=lambda row: (not row.available, row.server.label))

    def _owns(self, plugin: Plugin) -> bool:
        return self.viewer is not None and plugin.is_owned_by(self.viewer)

    def _sees_details(self, server: MCPServer) -> bool:
        return self.viewer is not None and server.details_visible_to(self.viewer)

    def _visible_tools(self, server: MCPServer) -> list[dict[str, Any]]:
        return (server.discovered_tools or []) if self._sees_details(server) else exposed_tools(server)

    def _tools_label(self, server: MCPServer) -> str:
        if server.tools_synced_at is None:
            return _("Tools not synced yet")
        on, total = len(exposed_tools(server)), len(self._visible_tools(server))
        if on < total:
            label = ngettext("MCP server · %(on)d of %(total)d tool", "MCP server · %(on)d of %(total)d tools", total)
            return label % {"on": on, "total": total}
        return ngettext("MCP server · %(count)d tool", "MCP server · %(count)d tools", on) % {"count": on}

    @staticmethod
    def _nested_label(server: MCPServer) -> str:
        """Where it connects and its tools. A host that comes from an option is its owner's to know."""
        if server.tools_synced_at is None:
            tools = _("Tools not synced yet")
        else:
            count = len(exposed_tools(server))
            tools = ngettext("%(count)d tool", "%(count)d tools", count) % {"count": count}
        return " · ".join(filter(None, [server.plugin_connection.host, tools]))
