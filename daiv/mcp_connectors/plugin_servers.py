"""The MCP servers of installed plugins, as :class:`~mcp_connectors.models.MCPServer` rows.

A row holds the URL and the headers as the plugin writes them. The owner's option values are filled in only to
connect, and stay out of the row, the pages and the logs.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Value
from django.db.models.functions import Concat
from django.utils.translation import gettext as _

from plugins.runs import RunPlugin
from plugins.user_config import UnsetOptionError

from automation.agent.mcp.hidden_values import HiddenValues
from automation.agent.mcp.schemas import UserMcpServer
from core.ssrf import PublicResolver
from mcp_connectors.models import MCPServer
from mcp_connectors.validators import validate_http_url

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from plugins.models import Plugin

    from core.models import LoadStatus

logger = logging.getLogger("daiv.mcp_connectors")


class ServerCantLoadError(Exception):
    """A plugin's server can't be connected to with the plugin's options as they are."""


class PluginServer:
    """One plugin's server, ready to connect with its owner's option values.

    Args:
        row: Its stored row.
        plugin: Its plugin, with the values.
    """

    def __init__(self, row: MCPServer, plugin: RunPlugin) -> None:
        self.row = row
        self.plugin = plugin

    @classmethod
    def of(cls, row: MCPServer) -> PluginServer:
        return cls(row, RunPlugin.of(row.plugin))  # ty: ignore[invalid-argument-type]

    def connection(self) -> UserMcpServer:
        """How to reach it, its options filled in.

        Raises :class:`ServerCantLoadError` when an option has no value, or its value makes no valid header, no valid
        URL or one on another host than the plugin names.
        """
        try:
            url = self.plugin.fill_connection(self.row.url)
            headers = {entry["name"]: self.plugin.fill_connection(entry["value"]) for entry in self.row.headers or []}
            validate_http_url(url)
            if not self.row.plugin_connection.leads_to_its_host(url, self.plugin.fill_connection):
                raise ValidationError("An option moves the URL to another host")
        except UnsetOptionError as exc:
            title = self.plugin.config.title(exc.args[0]) if exc.args[0] in self.plugin.config.options else exc.args[0]
            raise ServerCantLoadError(_("no value for the option “%(option)s”") % {"option": title}) from exc
        except ValidationError as exc:
            raise ServerCantLoadError(_("the plugin’s options don’t make a valid URL")) from exc
        if not all(value.replace("\t", " ").isprintable() and value.isascii() for value in headers.values()):
            raise ServerCantLoadError(_("the plugin’s options don’t make a valid header"))
        return UserMcpServer(
            type=self.row.transport,  # ty: ignore[invalid-argument-type]
            url=url,
            headers=headers or None,
            personal=self.row.is_user_scoped,
            tool_prefix=self.row.tool_prefix,
            hidden_values=self._hidden_values(),
        )

    def runtime_connection(self) -> UserMcpServer:
        """:meth:`connection` for a run, once the server's host is checked and the row says whether DAIV may reach it.

        Raises :class:`ServerCantLoadError` when DAIV may not.
        """
        server = self.connection()
        self._record_blocked(not self._reaches(server.url))
        if self.row.is_blocked:
            raise ServerCantLoadError(self._blocked_reason)
        return server

    @property
    def problem(self) -> str | None:
        """Why it can't load; ``None`` when it can. A host is looked up only when it was refused last time, and never
        for a disabled server."""
        try:
            server = self.connection()
        except ServerCantLoadError as exc:
            return str(exc)
        if self.row.is_blocked and self.row.is_loadable and not self._reaches(server.url, timeout=1.0):
            return self._blocked_reason
        return None

    @property
    def _blocked_reason(self) -> str:
        return _("its host resolves to an address DAIV can’t connect to")

    def _hidden_values(self) -> HiddenValues:
        """The option values the row uses, each with the reference the plugin writes for it."""
        config = self.plugin.config
        headers = {entry["name"]: entry["value"] for entry in self.row.headers or []}
        secret, plain = {}, {}
        for key in replace(self.row.plugin_connection, headers=headers).options:
            if value := config.connection_text(key):
                (secret if config.is_sensitive(key) else plain)[value] = f"${{user_config.{key}}}"
        return HiddenValues(self.row.url, secret, plain)

    @staticmethod
    def _reaches(url: str, *, timeout: float = 3.0) -> bool:
        return PublicResolver.reaches(urlsplit(url).hostname or "", timeout=timeout)

    def _record_blocked(self, is_blocked: bool) -> None:
        if self.row.is_blocked != is_blocked:
            self.row.is_blocked = is_blocked
            MCPServer.objects.filter(pk=self.row.pk).update(is_blocked=is_blocked)


class PluginServerRows:
    """The rows of ``plugin``'s MCP servers, which only a change of the plugin writes."""

    def __init__(self, plugin: Plugin) -> None:
        self.plugin = plugin

    def sync(self, new_status: LoadStatus, statuses: Mapping[str, LoadStatus]) -> None:
        """Make the rows match the plugin's active version. A server it adds gets ``new_status``, one ``statuses``
        names gets that status, and every other one keeps its own."""
        declared = self.plugin.active_version.manifest.servers
        rows = {row.plugin_server: row for row in self._rows()}
        self._rows().exclude(plugin_server__in=declared).delete()
        for name, server in declared.items():
            row = rows.get(name) or self._new_row(name, new_status)
            row.transport, row.url = server.transport, server.url
            row.headers = [
                {"name": header, "mode": MCPServer.HeaderMode.LITERAL.value, "value": value}
                for header, value in server.headers.items()
            ] or None
            row.status = statuses.get(name, row.status)
            row.save()
        if self._loadable_rows().exists():
            transaction.on_commit(partial(self._enqueue_tool_sync, self.plugin.pk), robust=True)

    def rename(self) -> None:
        """Name the rows after the plugin's new name. ``MCPServer.save`` refuses to, so that nothing else does."""
        prefix = Value(MCPServer.plugin_prefix(self.plugin.name))
        self._rows().update(name=Concat(prefix, F("plugin_server")))

    def sync_tools(self) -> None:
        """Ask each server that can load for its tools, for the pages to show."""
        from mcp_connectors import services

        for row in self._loadable_rows().select_related("plugin__active_version"):
            result = services.sync_discovered_tools(row)
            if not result["ok"]:
                logger.warning("Could not read the tools of the MCP server %r: %s", row.name, result["error"])

    def _rows(self):
        return MCPServer.objects.filter(plugin=self.plugin)

    def _loadable_rows(self):
        """The rows a run may load: none while the plugin is disabled, so DAIV sends its servers nothing."""
        return self._rows().loadable()

    def _new_row(self, name: str, status: LoadStatus) -> MCPServer:
        return MCPServer(
            name=f"{MCPServer.plugin_prefix(self.plugin.name)}{name}",
            source=MCPServer.Source.PLUGIN,
            plugin=self.plugin,
            plugin_server=name,
            scope=MCPServer.Visibility(self.plugin.scope),
            user=self.plugin.user,
            created_by=self.plugin.installer,
            status=status,
        )

    @staticmethod
    def _enqueue_tool_sync(plugin_id: int) -> None:
        from mcp_connectors.tasks import sync_plugin_tools_task

        sync_plugin_tools_task.enqueue(plugin_id)

    @classmethod
    def pool(cls, plugins: Sequence[Plugin]) -> list[MCPServer]:
        """The servers of ``plugins`` that are not ``disabled``, in the plugins' order."""
        by_id = {plugin.pk: plugin for plugin in plugins}
        if not by_id:
            return []
        rows = MCPServer.objects.filter(plugin__in=by_id).loadable()
        order = {pk: index for index, pk in enumerate(by_id)}
        pool = sorted(rows, key=lambda row: (order[row.plugin_id], row.plugin_server))
        for row in pool:
            row.plugin = by_id[row.plugin_id]
        return pool
