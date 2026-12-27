from __future__ import annotations

from django.tasks import task

from plugins.models import Plugin

from mcp_connectors.plugin_servers import PluginServerRows


@task
def sync_plugin_tools_task(plugin_id: int) -> None:
    """Read the tools of plugin ``plugin_id``'s MCP servers again; nothing to do when it was removed meanwhile."""
    if (plugin := Plugin.objects.filter(pk=plugin_id).first()) is not None:
        PluginServerRows(plugin).sync_tools()
