from __future__ import annotations

import logging
import tarfile
from typing import TYPE_CHECKING

from django.db import DatabaseError, OperationalError, ProgrammingError, transaction

from core.models import LoadStatus
from plugins.manifest import Manifest, ManifestReader
from plugins.models import Plugin, PluginVersion
from plugins.reasons import Code, PluginRefusedError
from plugins.signals import plugin_changed
from plugins.storage import PluginArchive

if TYPE_CHECKING:
    from plugins.models import PluginQuerySet

logger = logging.getLogger("daiv.plugins")


class SkippedServersUpgrade:
    """Reads again, from their stored archives, the installed plugins whose MCP servers an earlier release skipped.

    A version read again no longer lists a server as skipped for that reason, so a second run finds nothing to do.
    The servers join switched off, since their owner never reviewed the hosts.
    """

    def run(self) -> None:
        try:
            outdated = self._outdated()
        except OperationalError, ProgrammingError:
            logger.warning(
                "The plugin tables are not ready; skipping the upgrade of installed plugins (run migrations)."
            )
            return
        for plugin in outdated:
            try:
                with transaction.atomic():
                    self._read_again(plugin)
            except DatabaseError, OSError, PluginRefusedError, ValueError, tarfile.TarError:
                # Safe to continue: the plugin keeps the version it has, and the next deploy tries again.
                logger.exception("Could not read the installed plugin %r (pk=%s) again", plugin.name, plugin.pk)

    @staticmethod
    def _outdated() -> list[Plugin]:
        plugins: PluginQuerySet = Plugin.objects.filter(active_version__isnull=False).select_related("active_version")
        return [
            plugin
            for plugin in plugins
            if any(part.reason.code == Code.MCP_SERVERS for part in plugin.active_version.manifest.skipped)
        ]

    @classmethod
    def _read_again(cls, plugin: Plugin) -> None:
        old = plugin.active_version
        manifest = cls._manifest(plugin, old)
        plugin.active_version, _created = PluginVersion.objects.get_or_create(
            plugin=plugin,
            archive_digest=old.archive_digest,
            manifest_digest=manifest.digest,
            defaults={"commit": old.commit, "manifest_data": manifest.as_dict()},
        )
        plugin.save(update_fields=["active_version", "modified"])
        plugin_changed.send(sender=Plugin, plugin=plugin, new_server_status=LoadStatus.DISABLED, server_statuses={})

    @staticmethod
    def _manifest(plugin: Plugin, version: PluginVersion) -> Manifest:
        files = PluginArchive.load(version.archive_digest).files()
        return ManifestReader(files, folder_name=plugin.name, subdirectory=plugin.subdirectory).read()
