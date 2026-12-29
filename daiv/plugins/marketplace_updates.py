"""Keeps a plugin installed from a marketplace on what the marketplace lists: its entry, and the source that names.

It reads the listing its marketplace's last refresh stored, and moves the plugin with the steps and the holds of a
direct install's update (:class:`~plugins.updates.PluginUpdate`). A plugin whose entry leads elsewhere, is gone or can't
be used keeps its version, and updates again once the marketplace puts that right.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.utils import timezone

from plugins.archives import ArchiveFetcher
from plugins.manifest import ManifestReader
from plugins.marketplace_entries import ListedPlugin
from plugins.models import Plugin, PluginVersion, RefreshState
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.sources import ArchiveSource, PluginFetcher, SourceUnchangedError
from plugins.storage import PluginArchive
from plugins.updates import FollowedAccess, PluginUpdate, SourceKey

if TYPE_CHECKING:
    from plugins.manifest import Manifest
    from plugins.models import Marketplace
    from plugins.sources import FetchedPlugin, SourceFetcher

logger = logging.getLogger("daiv.plugins")


class ListedUpdate:
    """What a marketplace lists for a plugin installed from it, against what the plugin follows.

    Args:
        plugin: The plugin.
        listed: Its entry now.
    """

    def __init__(self, plugin: Plugin, listed: ListedPlugin) -> None:
        self._plugin = plugin
        self._listed = listed
        self.source = listed.source
        self.access = FollowedAccess(self.source.url, plugin.repository)

    @property
    def _is_same_entry(self) -> bool:
        return self._listed.entry.digest == self._plugin.entry_digest

    @property
    def _is_in_marketplace(self) -> bool:
        """Whether the plugin is a folder of the marketplace's own repository."""
        return self._listed.entry.folder is not None

    @property
    def is_known(self) -> bool:
        """Whether the plugin is up to date with the entry, told without a fetch."""
        source = self.source
        fixed = source.sha256 if isinstance(source, ArchiveSource) else source.ref if source.is_pinned else ""
        return self._is_same_entry and fixed == self._plugin.known_commit

    def stopped(self) -> RefreshState | None:
        """Why the plugin may not follow the entry's source; ``None`` when it may.

        Raises :class:`PluginRefusedError` when the platform does not answer.
        """
        if self.is_known and self._is_in_marketplace:
            # The marketplace's refresh has just checked their repository.
            return None
        recorded = self._plugin.source
        if isinstance(self.source, ArchiveSource):
            if self.source.host != recorded.host:
                return RefreshState.HOST_CHANGED
            return None if isinstance(recorded, ArchiveSource) else RefreshState.REPOSITORY_CHANGED
        if isinstance(recorded, ArchiveSource):
            return RefreshState.REPOSITORY_CHANGED
        is_same_url = self.source.repository == recorded.repository
        if self._plugin.repository is None:
            return None if is_same_url else RefreshState.REPOSITORY_CHANGED
        path = self._plugin.repository_path
        state = self.access.stopped(path, None)
        if self.access.found is None and not is_same_url and self.access.addresses.repo_id(self.source.url) != path:
            return RefreshState.REPOSITORY_CHANGED
        return state

    def fetch(self) -> tuple[FetchedPlugin, Manifest]:
        """What the entry leads to.

        Raises :class:`SourceUnchangedError` when the plugin is up to date with it, and :class:`PluginRefusedError` when
        DAIV can't fetch it or update the plugin to it.
        """
        fetcher: SourceFetcher[Any]
        if isinstance(self.source, ArchiveSource):
            fetcher = ArchiveFetcher(self.source)
        else:
            known_commit = self._plugin.known_commit if self._is_same_entry else ""
            fetcher = PluginFetcher(self.source, platform=self.access, known_commit=known_commit)
        fetched = fetcher.fetch()
        manifest = ManifestReader(
            fetched.files,
            folder_name=fetched.folder_name,
            subdirectory=self.source.subdirectory,
            check=fetcher.check,
            listed=self._listed.entry.manifest,
        ).read()
        if manifest.name != self._plugin.name:
            raise PluginRefusedError.invalid_manifest(Code.NAME_CHANGED, old=self._plugin.name, new=manifest.name)
        return fetched, manifest

    @property
    def followed(self) -> dict[str, Any]:
        """The fields the plugin keeps of what it is up to date with, besides the commit."""
        fields = self.source.as_record() | {"entry_digest": self._listed.entry.digest}
        if self._plugin.repository is not None:
            fields["repository_path"] = self._repository_path
        return fields

    @property
    def _repository_path(self) -> str:
        """Where the recorded repository is now, renamed or not."""
        if self._is_in_marketplace:
            return self._listed.marketplace.repository_path or self._plugin.repository_path
        return self.access.found.slug if self.access.found else self._plugin.repository_path


class MarketplacePluginRefresh:
    """One refresh of a plugin installed from a marketplace. It writes nothing to a plugin that lost its marketplace
    meanwhile, or that another one brings updates to by then.

    Args:
        plugin_id: The plugin.
    """

    def __init__(self, plugin_id: int) -> None:
        self._plugin_id = plugin_id

    def run(self) -> None:
        installed = Plugin.objects.exclude(marketplace_name="").filter(active_version__isnull=False)
        plugins = installed.select_related("active_version", "marketplace").defer("active_version__manifest_data")
        plugin = plugins.filter(pk=self._plugin_id).first()
        if plugin is None:
            return
        if plugin.marketplace is None or plugin.marketplace.needs_attention:
            self._record(plugin)
            return
        try:
            listed = self._listed(plugin, plugin.marketplace)
            if listed is not None:
                self._refresh(plugin, ListedUpdate(plugin, listed))
        except PluginRefusedError as refused:
            self._fail(plugin, refused.reason)
        except Exception:
            # Safe to end here: the plugin keeps its version, and the next refresh tries again.
            logger.exception(
                "Could not refresh the plugin %s from its marketplace source %s", plugin.pk, self._source_id(plugin)
            )
            self._fail(plugin, Reason.of(Code.INTERRUPTED))

    def _listed(self, plugin: Plugin, marketplace: Marketplace) -> ListedPlugin | None:
        """The plugin's entry; ``None`` once the plugin stopped because it has none that DAIV can use.

        Raises :class:`PluginRefusedError` for an entry that leads out of the marketplace's repository.
        """
        try:
            return ListedPlugin.of(marketplace, plugin.marketplace_entry)
        except PluginRefusedError as refused:
            match refused.reason.code:
                case Code.ENTRY_ESCAPES:
                    raise
                case Code.ENTRY_GONE:
                    self._stop(plugin, RefreshState.DELISTED)
                case _:
                    self._stop(plugin, RefreshState.ENTRY_UNUSABLE, refused.reason)
        return None

    def _refresh(self, plugin: Plugin, update: ListedUpdate) -> None:
        if state := update.stopped():
            self._stop(plugin, state)
            return
        if update.is_known:
            self._settle(plugin, update)
            return
        try:
            fetched, manifest = update.fetch()
        except SourceUnchangedError:
            self._settle(plugin, update)
            return
        archive = PluginArchive.build(fetched.files)
        with transaction.atomic():
            locked = self._linked(plugin).select_for_update().first()
            if locked is not None:
                archive.store()
                version = PluginVersion.objects.record(locked, fetched.commit, archive.digest, manifest)
                PluginUpdate(locked).offer(version)
                self._settle(plugin, update, checked_commit=fetched.commit)

    def _settle(self, plugin: Plugin, update: ListedUpdate, **fields: Any) -> None:
        """Record that ``plugin`` is up to date with its entry."""
        self._record(plugin, refresh_state="", refresh_reason=None, **update.followed, **fields)

    def _stop(self, plugin: Plugin, state: RefreshState, reason: Reason | None = None) -> None:
        """Record that ``plugin`` may not follow its entry, for ``state``."""
        if state != plugin.refresh_state:
            logger.error(
                "The plugin %s stopped following its marketplace source %s: %s",
                plugin.pk,
                self._source_id(plugin),
                reason.code.value if reason else state.value,
            )
        self._record(plugin, refresh_state=state, refresh_reason=reason.as_dict() if reason else None)

    def _fail(self, plugin: Plugin, reason: Reason) -> None:
        logger.error(
            "Could not refresh the plugin %s from its marketplace source %s: %s",
            plugin.pk,
            self._source_id(plugin),
            reason.code.value,
        )
        self._record(plugin, refresh_state=RefreshState.FAILED, refresh_reason=reason.as_dict())

    def _record(self, plugin: Plugin, **fields: Any) -> None:
        self._linked(plugin).update(checked_at=timezone.now(), **fields)

    @staticmethod
    def _source_id(plugin: Plugin) -> str:
        return SourceKey.of_marketplace(plugin.marketplace).id

    @staticmethod
    def _linked(plugin: Plugin) -> Any:
        """``plugin``'s row, while it has the marketplace it was read with."""
        return Plugin.objects.filter(pk=plugin.pk, marketplace=plugin.marketplace_id)
