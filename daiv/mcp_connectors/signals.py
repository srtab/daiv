from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.dispatch import receiver

from plugins.signals import plugin_changed, plugin_renamed

from mcp_connectors.plugin_servers import PluginServerRows

if TYPE_CHECKING:
    from collections.abc import Mapping

    from plugins.models import Plugin

    from core.models import LoadStatus


@receiver(plugin_changed, dispatch_uid="mcp_connectors.sync_plugin_servers")
def sync_plugin_servers(
    sender: type,
    plugin: Plugin,
    new_server_status: LoadStatus,
    server_statuses: Mapping[str, LoadStatus],
    **kwargs: Any,
) -> None:
    PluginServerRows(plugin).sync(new_server_status, server_statuses)


@receiver(plugin_renamed, dispatch_uid="mcp_connectors.rename_plugin_servers")
def rename_plugin_servers(sender: type, plugin: Plugin, **kwargs: Any) -> None:
    PluginServerRows(plugin).rename()
