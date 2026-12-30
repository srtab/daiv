from __future__ import annotations

import logging
import tarfile
from dataclasses import replace
from itertools import product
from typing import TYPE_CHECKING

from django.db import DatabaseError, OperationalError, ProgrammingError, transaction

from core.models import LoadStatus
from plugins.hook_announcements import HookAnnouncement
from plugins.hooks import SUPPORTED_EVENTS
from plugins.manifest import ListedManifest, ManifestReader, PartKind, SkippedPart
from plugins.marketplace_listing import Listing, NoEntry
from plugins.models import Plugin, PluginVersion
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.signals import plugin_changed
from plugins.storage import PluginArchive

if TYPE_CHECKING:
    from collections.abc import Mapping

    from plugins.manifest import Manifest, Part
    from plugins.models import PluginQuerySet
    from plugins.sources import PluginFile

logger = logging.getLogger("daiv.plugins")


class SkippedPartsUpgrade:
    """Reads again, from their stored archives, the installed plugins with a kind of part an earlier release skipped.

    Only that kind's parts and skipped parts change. A version read again no longer lists a part as skipped for that
    reason, so a second run finds nothing to do. The MCP servers join switched off, since their owner never reviewed
    the hosts. The hooks run from the next run on, and their owner is told.
    """

    KINDS = {Code.MCP_SERVERS: PartKind.MCP_SERVER, Code.AGENTS: PartKind.AGENT, Code.HOOKS: PartKind.HOOKS}
    VERSIONS = ("active_version", "held_version")

    def run(self) -> None:
        try:
            outdated = self._outdated()
        except OperationalError, ProgrammingError:
            logger.warning(
                "The plugin tables are not ready; skipping the upgrade of installed plugins (run migrations)."
            )
            return
        for plugin, field in product(outdated, self.VERSIONS):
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
        return version is not None and bool(cls._outdated_kinds(version.manifest))

    @classmethod
    def _outdated_kinds(cls, manifest: Manifest) -> frozenset[PartKind]:
        """The kinds ``manifest`` lists as skipped for a reason that no longer holds."""
        return frozenset(kind for part in manifest.skipped if (kind := cls._kind_now_read(part.reason)) is not None)

    @classmethod
    def _kind_now_read(cls, reason: Reason) -> PartKind | None:
        if reason.code == Code.HOOK_EVENT:
            return PartKind.HOOKS if reason.params["event"] in SUPPORTED_EVENTS else None
        return cls.KINDS.get(reason.code)

    @classmethod
    def _read_again(cls, plugin_id: int, field: str) -> None:
        # A refresh or an approval may have moved the plugin to another version since it was listed.
        plugin = Plugin.objects.select_for_update().filter(pk=plugin_id).first()
        if plugin is None or not cls._is_outdated(old := getattr(plugin, field)):
            return
        entry = plugin.marketplace_entry
        if field == "held_version":
            entry = plugin.held_entry or entry
        manifest = StoredVersion(plugin, old, entry).read_again(cls._outdated_kinds(old.manifest))
        setattr(plugin, field, PluginVersion.objects.record(plugin, old.commit, old.archive_digest, manifest))
        plugin.save(update_fields=[field, "modified"])
        plugin_changed.send(sender=Plugin, plugin=plugin, new_server_status=LoadStatus.DISABLED, server_statuses={})
        if field == "active_version":
            HookAnnouncement(plugin, old).of_release()


class StoredVersion:
    """An installed version, read again from its stored archive and its marketplace's stored listing.

    Args:
        plugin: The plugin.
        version: Its active or its held version.
        entry: The marketplace entry the version is from; empty for a plugin that isn't from a marketplace.
    """

    def __init__(self, plugin: Plugin, version: PluginVersion, entry: str) -> None:
        self._plugin = plugin
        self._manifest = version.manifest
        self._digest = version.archive_digest
        self._entry = entry

    def read_again(self, kinds: frozenset[PartKind]) -> Manifest:
        """The version's manifest with its parts and skipped parts of ``kinds`` as DAIV reads them now."""
        files = PluginArchive.load(self._digest).files()
        read, lost_parts, lost_skipped = self._read(files)
        old = self._manifest
        return replace(
            old,
            parts=ManifestReader.in_order([
                *(part for part in old.parts if part.kind not in kinds),
                *(part for part in (*read.parts, *lost_parts) if part.kind in kinds),
            ]),
            skipped=ManifestReader.skipped_in_order([
                *(part for part in old.skipped if part.kind not in kinds),
                *(part for part in (*read.skipped, *lost_skipped) if part.kind in kinds),
            ]),
        )

    def _read(self, files: Mapping[str, PluginFile]) -> tuple[Manifest, list[Part], list[SkippedPart]]:
        """The manifest read again. When its marketplace entry can't be used now, also the hooks that came from it: the
        ones that run, and the skipped ones."""
        if not self._plugin.is_from_marketplace:
            return self._reader(files).read(), [], []
        if (listed := self._listed()) is not None:
            try:
                return self._reader(files, listed).read(), [], []
            except PluginRefusedError as refused:
                if refused.reason.code != Code.CONFLICTING_MANIFESTS:
                    raise
        # The entry gave the options of a plugin without a plugin.json.
        reader = self._reader(files, ListedManifest({"name": self._plugin.name, "userConfig": self._manifest.options}))
        manifest = reader.read()
        own = reader.own_hook_paths
        parts = [part for part in self._manifest.of_kind(PartKind.HOOKS) if part.path not in own]
        skipped = [
            replace(part, reason=Reason.of(Code.HOOK_ENTRY))
            for part in self._manifest.skipped
            if part.kind == PartKind.HOOKS and part.reason.code != Code.HOOK_FRONTMATTER and part.path not in own
        ]
        return manifest, parts, skipped

    def _reader(self, files: Mapping[str, PluginFile], listed: ListedManifest | None = None) -> ManifestReader:
        plugin = self._plugin
        return ManifestReader(files, folder_name=plugin.name, subdirectory=plugin.subdirectory, listed=listed)

    def _listed(self) -> ListedManifest | None:
        """What the marketplace's entry says of the plugin, found as a refresh finds it."""
        plugin = self._plugin
        if plugin.marketplace is None:
            return None
        entry = Listing(plugin.marketplace.document).entry_for(plugin, self._entry)
        return None if isinstance(entry, NoEntry) or entry.problem is not None else entry.manifest
