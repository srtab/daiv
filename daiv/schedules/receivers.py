from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.dispatch import receiver

from mcp_connectors.selection import PluginSwitchRename
from plugins.signals import plugin_renamed

from schedules.models import ScheduledJob

if TYPE_CHECKING:
    from plugins.models import Plugin


@receiver(plugin_renamed, dispatch_uid="schedules.move_plugin_switches")
def move_plugin_switches(sender: type, plugin: Plugin, old_name: str, **kwargs: Any) -> None:
    """Give each schedule its switches under the plugin's new name."""
    rename = PluginSwitchRename(old_name, plugin.name)
    schedules = ScheduledJob.objects.exclude(plugin_overrides={}, mcp_overrides={}).order_by("pk")
    for row in schedules.select_for_update(no_key=True).values("pk", "plugin_overrides", "mcp_overrides"):
        if changed := rename.changed(row):
            ScheduledJob.objects.filter(pk=row["pk"]).update(**changed)
