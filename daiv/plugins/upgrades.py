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


class SkippedPartsUpgrade:
    """Reads again, from their stored archives, the installed plugins with a kind of part an earlier release skipped.

    A version read again no longer lists a part as skipped for that reason, so a second run finds nothing to do.
    The MCP servers join switched off, since their owner never reviewed the hosts.
    """

    CODES = frozenset({Code.MCP_SERVERS, Code.AGENTS})
    VERSIONS = ("active_version", "held_version")

    def run(self) -> None:
        try:
            outdated = self._outdated()
        except OperationalError, ProgrammingError:
            logger.warning(
                "The plugin tables are not ready; skipping the upgrade of installed plugins (run migrations)."
            )
            return
        for plugin, field in ((plugin, field) for plugin in outdated for field in self.VERSIONS):
            try:
                with transaction.atomic():
                    self._read_again(plugin.pk, field)
            except DatabaseError, OSError, PluginRefusedError, ValueError, tarfile.TarError:
                # Safe to continue: the plugin keeps the version it has, and the next deploy tries again.
                logger.exception(
                    "Could not read the %s of the installed plugin %r (pk=%s) again", field, plugin.name, plugin.pk
                )

    @classmethod
    def _outdated(cls) -> list[Plugin]:
        plugins: PluginQuerySet = Plugin.objects.filter(active_version__isnull=False).select_related(*cls.VERSIONS)
        return [plugin for plugin in plugins if any(cls._is_outdated(getattr(plugin, field)) for field in cls.VERSIONS)]

    @classmethod
    def _is_outdated(cls, version: PluginVersion | None) -> bool:
        return version is not None and any(part.reason.code in cls.CODES for part in version.manifest.skipped)

    @classmethod
    def _read_again(cls, plugin_id: int, field: str) -> None:
        # A refresh or an approval may have moved the plugin to another version since it was listed.
        plugin = Plugin.objects.select_for_update().filter(pk=plugin_id).first()
        if plugin is None or not cls._is_outdated(old := getattr(plugin, field)):
            return
        manifest = cls._manifest(plugin, old)
        setattr(plugin, field, PluginVersion.objects.record(plugin, old.commit, old.archive_digest, manifest))
        plugin.save(update_fields=[field, "modified"])
        plugin_changed.send(sender=Plugin, plugin=plugin, new_server_status=LoadStatus.DISABLED, server_statuses={})

    @staticmethod
    def _manifest(plugin: Plugin, version: PluginVersion) -> Manifest:
        files = PluginArchive.load(version.archive_digest).files()
        return ManifestReader(files, folder_name=plugin.name, subdirectory=plugin.subdirectory).read()
