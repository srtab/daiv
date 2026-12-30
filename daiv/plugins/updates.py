"""Keeps installed plugins on their sources' latest commits: the refresh of one source, what its new version does to
each plugin that follows it, and the deletion of versions no longer in use.

A new version that moves data to a new place, or that needs a value, is held beside the active one until its owner
releases it (:class:`~plugins.holds.UpdateHolds`). A refresh that fails leaves the active version as it is.
"""

from __future__ import annotations

import hashlib
import logging
import re
from abc import ABC, abstractmethod
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, ClassVar, Self

from django.apps import apps
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone
from django.utils.timesince import timeuntil

from apscheduler.triggers.cron import CronTrigger

from core.constants import TASK_QUEUE_DEFAULT, TASK_QUEUE_INTERACTIVE
from core.encryption import DecryptionError
from core.models import LoadStatus, SiteConfiguration
from core.site_settings import MODEL_MAP_FIELDS
from plugins.conf import settings
from plugins.locks import OwnerLock
from plugins.manifest import ManifestReader
from plugins.models import ChangeReason, MarketplaceChange, Plugin, PluginScope, PluginVersion, RefreshState
from plugins.platform import RecordedRepository, RefreshAccess
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.signals import plugin_changed, plugin_hooks_changed, plugin_renamed
from plugins.sources import GitSource, PluginFetcher, SourceUnchangedError
from plugins.storage import PluginArchive

if TYPE_CHECKING:
    from datetime import datetime

    from django.tasks import Task

    from accounts.models import User
    from plugins.manifest import Manifest
    from plugins.models import FollowedSource, Marketplace, PluginQuerySet
    from plugins.user_config import OptionValues

logger = logging.getLogger("daiv.plugins")


class FollowedAccess(RefreshAccess):
    """What a refresh may fetch a source with, and whether it may still follow the source."""

    def stopped(self, path: str, user: User | None) -> RefreshState | None:
        """Why the recorded repository, last known at ``path``, may not be followed for ``user``, or for DAIV itself
        for ``None``. A person who can't view the repository the source leads to is told only that, not that it is
        another one."""
        found = self.found
        is_viewable = self.is_viewable(found.slug if found else path, user)
        if found is not None and not self.is_recorded and (is_viewable or user is None):
            return RefreshState.REPOSITORY_CHANGED
        if not is_viewable or (found is None and user is None):
            return RefreshState.ACCESS_LOST
        return None


class PluginRename:
    """The keys and the record that follow a plugin to its new name, in the transaction that gives it.

    Args:
        plugin: The plugin, stored under its new name.
        old_name: Its name before.
    """

    def __init__(self, plugin: Plugin, old_name: str) -> None:
        self._plugin = plugin
        self._old_name = old_name

    def apply(self, reason: ChangeReason, *, by_admin: bool) -> None:
        """Move what is kept under the old name. A rename that an admin released is no news to the admins."""
        self._move_models()
        MarketplaceChange.objects.create(
            plugin=self._plugin,
            old_name=self._old_name,
            new_name=self._plugin.name,
            marketplace_name=self._plugin.marketplace_name,
            reason=reason,
            is_dismissed=by_admin,
        )
        plugin_renamed.send(sender=Plugin, plugin=self._plugin, old_name=self._old_name)

    def _move_models(self) -> None:
        """Move the models the site sets for the plugin's skills and subagents. One an admin already set under the new
        name stays, unless a moved one replaces it."""
        config = SiteConfiguration.objects.select_for_update().first()
        if config is None:
            return
        old, new = f"{self._old_name}:", f"{self._plugin.name}:"
        changed = []
        for field in sorted(MODEL_MAP_FIELDS):
            models = getattr(config, field)
            moved = {new + key.removeprefix(old): choice for key, choice in models.items() if key.startswith(old)}
            if moved:
                kept = {key: choice for key, choice in models.items() if not key.startswith(old)}
                setattr(config, field, kept | moved)
                changed.append(field)
        if changed:
            config.save(update_fields=changed)


class PluginUpdate:
    """Moves one plugin to another version. Every method runs in a transaction that holds the plugin's row, and before
    it :meth:`OwnerLock.for_update_of <plugins.locks.OwnerLock.for_update_of>`.

    Args:
        plugin: The plugin, read under its lock.
    """

    def __init__(self, plugin: Plugin) -> None:
        self.plugin = plugin

    def offer(self, version: PluginVersion, entry: str = "") -> None:
        """Make ``version`` the update: activate it, or hold it until its owner releases it. It replaces the update
        held before, with the approval and the values that one got. ``entry`` names the marketplace entry it is from,
        which the plugin follows once it runs the version."""
        plugin = self.plugin
        if version.pk == plugin.active_version_id:
            self._drop_held()
            plugin.marketplace_entry = entry
        else:
            if version.pk != plugin.held_version_id:
                self._drop_held()
                plugin.held_version = version
            plugin.held_entry = entry
        self.settle()

    def settle(self, *, by_admin: bool = False) -> bool:
        """Store the plugin, with its held update activated if nothing holds that anymore; return whether it was. The
        update may rename the plugin, unless another one of its owner has the name."""
        plugin = self.plugin
        old_name, old_entry, old_version = plugin.name, plugin.marketplace_entry, plugin.active_version
        is_released = plugin.held_version is not None and plugin.holds.is_clear and not plugin.is_held_name_taken
        if is_released:
            self._keep_values()
            plugin.name = plugin.held_version.manifest.name
            plugin.marketplace_entry = plugin.held_entry or old_entry
            plugin.active_version = plugin.held_version
            self._drop_held()
            if plugin.refresh_state == RefreshState.NAME_TAKEN:
                plugin.refresh_state, plugin.refresh_reason = "", None
        plugin.save(
            update_fields=[
                "name",
                "marketplace_entry",
                "held_entry",
                "refresh_state",
                "refresh_reason",
                "active_version",
                "held_version",
                "held_is_approved",
                "_option_values_encrypted",
                "_held_option_values_encrypted",
                "modified",
            ]
        )
        PluginVersion.objects.filter(plugin=plugin).mark_retired()
        if plugin.name != old_name:
            is_followed = plugin.marketplace_entry != old_entry
            reason = ChangeReason.ENTRY_RENAMED if is_followed else ChangeReason.PLUGIN_RENAMED
            PluginRename(plugin, old_name).apply(reason, by_admin=by_admin)
        if is_released:
            plugin_changed.send(sender=Plugin, plugin=plugin, new_server_status=LoadStatus.ACTIVE, server_statuses={})
            if not by_admin:
                self._announce_hooks(old_version)
        return is_released

    def _announce_hooks(self, old_version: PluginVersion) -> None:
        """Tell, once the update is stored, which hooks it adds or changes."""
        plugin = self.plugin
        added = Counter(plugin.active_version.manifest.hooks) - Counter(old_version.manifest.hooks)
        if added:
            announce = partial(
                plugin_hooks_changed.send_robust, sender=Plugin, plugin=plugin, hooks=list(added.elements())
            )
            transaction.on_commit(announce, robust=True)

    def _drop_held(self) -> None:
        self.plugin.held_version = None
        self.plugin.held_entry = ""
        self.plugin.held_is_approved = False
        self.plugin.held_option_values = None

    def _keep_values(self) -> None:
        """Keep the values the held version declares an option for. One left behind could reach the agent if a later
        version declared its option again, no longer as a secret."""
        config = self.plugin.held_config
        self.plugin.keep_values({key: value for key, value in config.values.items() if key in config.options})


@dataclass(frozen=True)
class SourceKey:
    """What two plugins share when one fetch serves both."""

    url: str
    ref: str
    subdirectory: str
    repository_platform: str
    repository_id: str

    @classmethod
    def of(cls, plugin: Plugin) -> Self:
        return cls(**{name: getattr(plugin, name) for name in cls.__dataclass_fields__})

    @classmethod
    def of_marketplace(cls, marketplace: Marketplace) -> Self:
        return cls(marketplace.url, marketplace.ref, "", marketplace.repository_platform, marketplace.repository_id)

    @classmethod
    def all(cls) -> list[Self]:
        """Every source a refresh follows, once."""
        rows = Plugin.objects.refreshable().order_by().values(*cls.__dataclass_fields__).distinct()
        return [cls(**row) for row in rows]

    @property
    def id(self) -> str:
        """Names the source in logs."""
        return hashlib.sha384("\0".join(asdict(self).values()).encode()).hexdigest()[:16]

    @property
    def source(self) -> GitSource:
        return GitSource(url=self.url, ref=self.ref, subdirectory=self.subdirectory)

    @property
    def repository(self) -> RecordedRepository | None:
        """The recorded repository, without its path, which a rename may have changed for some of the plugins."""
        if not self.repository_id:
            return None
        return RecordedRepository(self.repository_platform, self.repository_id, "")

    def plugins(self) -> PluginQuerySet:
        return Plugin.objects.refreshable().filter(**asdict(self))


class SourceRefresh:
    """One refresh of a source, for every plugin that follows it: at most one fetch.

    Args:
        key: The source.
    """

    def __init__(self, key: SourceKey) -> None:
        self.key = key
        self._access = FollowedAccess(key.url, key.repository)
        self._waiting: dict[int, Plugin] = {}

    def run(self) -> None:
        plugins = self.key.plugins().select_related("user", "active_version").defer("active_version__manifest_data")
        self._waiting = {plugin.pk: plugin for plugin in plugins.order_by("pk")}
        if not self._waiting:
            return
        try:
            self._refresh()
        except SourceUnchangedError:
            for plugin in list(self._waiting.values()):
                self._settle(plugin)
        except PluginRefusedError as refused:
            self._fail_waiting(refused.reason)
        except Exception:
            # Safe to end here: each plugin keeps its version, and the next refresh tries again.
            logger.exception("Could not refresh the plugin source %s", self.key.id)
            self._fail_waiting(Reason.of(Code.INTERRUPTED))

    def _refresh(self) -> None:
        if self.key.repository is not None:
            for plugin in list(self._waiting.values()):
                if state := self._access.stopped(plugin.repository_path, plugin.user):
                    self._stop(plugin, state)
            if self._waiting and self._access.found is None:
                raise PluginRefusedError(Code.NOT_FOUND)
        if not self._waiting:
            return
        commits = {plugin.known_commit for plugin in self._waiting.values()}
        known_commit = commits.pop() if len(commits) == 1 else ""
        fetcher = PluginFetcher(self.key.source, platform=self._access, known_commit=known_commit)
        fetched = fetcher.fetch()
        for plugin in list(self._waiting.values()):
            if plugin.known_commit == fetched.commit:
                self._settle(plugin)
        manifest = ManifestReader(
            fetched.files, folder_name=fetched.folder_name, subdirectory=self.key.subdirectory, check=fetcher.check
        ).read()
        archive = PluginArchive.build(fetched.files)
        for plugin in list(self._waiting.values()):
            self._update(plugin, fetched.commit, archive, manifest)

    def _update(self, plugin: Plugin, commit: str, archive: PluginArchive, manifest: Manifest) -> None:
        try:
            if manifest.name != plugin.name:
                raise PluginRefusedError.invalid_manifest(Code.NAME_CHANGED, old=plugin.name, new=manifest.name)
            with transaction.atomic():
                locked = Plugin.objects.select_for_update().filter(pk=plugin.pk).first()
                if locked is not None:
                    archive.store()
                    PluginUpdate(locked).offer(PluginVersion.objects.record(locked, commit, archive.digest, manifest))
        except PluginRefusedError as refused:
            self._fail(plugin, refused.reason)
        except Exception:
            # Safe to continue: this plugin keeps its version, and the source's others get theirs.
            logger.exception("Could not update the plugin %s from its source %s", plugin.pk, self.key.id)
            self._fail(plugin, Reason.of(Code.INTERRUPTED))
        else:
            self._settle(plugin, checked_commit=commit)

    def _settle(self, plugin: Plugin, **fields: Any) -> None:
        """Record that ``plugin`` is up to date with its source."""
        if self._access.found is not None:
            fields["repository_path"] = self._access.found.slug
        self._record(plugin, "", None, **fields)

    def _stop(self, plugin: Plugin, state: RefreshState) -> None:
        """Record that ``plugin`` may not follow its source, for ``state``."""
        if state != plugin.refresh_state:
            logger.log(
                self._level(plugin),
                "The plugin %s stopped following its source %s: %s",
                plugin.pk,
                self.key.id,
                state.value,
            )
        self._record(plugin, state, None)

    def _fail_waiting(self, reason: Reason) -> None:
        for plugin in list(self._waiting.values()):
            self._fail(plugin, reason)

    def _fail(self, plugin: Plugin, reason: Reason) -> None:
        logger.log(
            self._level(plugin),
            "Could not refresh the plugin %s from its source %s: %s",
            plugin.pk,
            self.key.id,
            reason.code.value,
        )
        self._record(plugin, RefreshState.FAILED, reason.as_dict())

    @staticmethod
    def _level(plugin: Plugin) -> int:
        """Only the operators can mend a global plugin's source."""
        return logging.ERROR if plugin.scope == PluginScope.GLOBAL else logging.WARNING

    def _record(self, plugin: Plugin, state: str, reason: dict[str, Any] | None, **fields: Any) -> None:
        self._waiting.pop(plugin.pk, None)
        Plugin.objects.filter(pk=plugin.pk).update(
            refresh_state=state, refresh_reason=reason, checked_at=timezone.now(), **fields
        )


class RefreshSchedule:
    """When the scheduled refresh runs, read as the scheduler reads ``PLUGINS_REFRESH_CRON``."""

    def __init__(self) -> None:
        self._trigger = CronTrigger.from_crontab(settings.REFRESH_CRON, timezone=timezone.get_default_timezone())

    @property
    def next_check(self) -> datetime | None:
        return self._after(timezone.now())

    @property
    def interval(self) -> str:
        """The time between the next two refreshes: ``30 minutes``."""
        first = self.next_check
        second = self._after(first + timedelta(seconds=1)) if first else None
        return timeuntil(second, first) if first and second else ""

    def _after(self, moment: datetime) -> datetime | None:
        return self._trigger.get_next_fire_time(None, moment)


class SourceRefreshRequest[T: FollowedSource](ABC):
    """A person's **Refresh** of one plugin or marketplace, as its page follows it: what it was at, kept in the cache
    until some refresh of its source has ended. It isn't deleted then, since two admins may follow one source.

    Args:
        item: The plugin or marketplace as it is now.
    """

    # What the task may wait in its queue and for another refresh of the source, besides its own fetches.
    MARGIN_SECONDS = 600
    KEY: ClassVar[str]

    def __init__(self, item: T) -> None:
        self.item = item
        self._key = f"{self.KEY}:{item.pk}"
        self._before = cache.get(self._key)

    @property
    @abstractmethod
    def version(self) -> int | str | None:
        """What moves when a refresh finds something new."""

    @abstractmethod
    def _task(self) -> tuple[Task, dict[str, Any]]:
        """The task that refreshes the source, and its arguments."""

    @property
    def _fetch_count(self) -> int:
        """How many fetches the task makes at most."""
        return 1

    def start(self, person: User) -> None:
        """Queue the refresh of the source for ``person``, unless one that somebody asked for is still going.

        The first of a person's goes ahead of long runs. Those they add while it is going don't, since each holds a
        worker that everyone's short tasks share.
        """
        if self.is_running:
            return
        timeout = self._fetch_count * settings.FETCH_TIMEOUT_SECONDS + self.MARGIN_SECONDS
        slot = f"plugins:refresh-slot:{person.pk}"
        queue_name = TASK_QUEUE_DEFAULT if self._is_going(cache.get(slot)) else TASK_QUEUE_INTERACTIVE
        self._before = {"checked_at": self.item.checked_at, "version": self.version, "name": str(self.item)}
        cache.set(self._key, self._before, timeout)
        if queue_name == TASK_QUEUE_INTERACTIVE:
            cache.set(slot, (self.item._meta.label, self.item.pk, self._key), timeout)
        task, arguments = self._task()
        try:
            # Not left to a scheduled one, which may wait behind long runs.
            replace(task, dedup=False, queue_name=queue_name).enqueue(**arguments)
        except Exception:
            cache.delete(self._key)
            raise

    @staticmethod
    def _is_going(asked: tuple[str, int, str] | None) -> bool:
        """Whether the refresh a person's slot names, of a plugin or of a marketplace, hasn't ended."""
        if asked is None or (before := cache.get(asked[2])) is None:
            return False
        item = apps.get_model(asked[0])._default_manager.filter(pk=asked[1])
        return before["checked_at"] in item.values_list("checked_at", flat=True)

    @property
    def is_running(self) -> bool:
        return self._before is not None and self._before["checked_at"] == self.item.checked_at

    @property
    def is_known(self) -> bool:
        """Whether the cache still says what the item was at when somebody asked."""
        return self._before is not None

    @property
    def has_updated(self) -> bool:
        return self._before is not None and self._before["version"] != self.version

    @property
    def name_before(self) -> str:
        """What the item was named when somebody asked."""
        return str(self._before.get("name", self.item)) if self._before else str(self.item)

    @classmethod
    def name_of_removed(cls, item_id: int) -> str:
        """The name an item that is gone had when somebody asked for its refresh; empty when nobody did lately."""
        return (cache.get(f"{cls.KEY}:{item_id}") or {}).get("name", "")


class RefreshRequest(SourceRefreshRequest[Plugin]):
    """An owner's **Refresh** of one plugin, and first of the marketplace it was installed from."""

    KEY = "plugins:refresh"

    @property
    def version(self) -> int | None:
        return self.item.active_version_id

    def _task(self) -> tuple[Task, dict[str, Any]]:
        from plugins.tasks import refresh_marketplace_then_plugin_task, refresh_source_task

        if self.item.is_from_marketplace:
            return refresh_marketplace_then_plugin_task, {"plugin_id": self.item.pk}
        return refresh_source_task, asdict(SourceKey.of(self.item))

    @property
    def _fetch_count(self) -> int:
        return 2 if self.item.is_from_marketplace else 1

    def start(self, person: User) -> None:
        if self.item.is_followed:
            super().start(person)


class HeldUpdate:
    """The update held for a plugin, as its owner releases it.

    Args:
        plugin_id: The plugin.
        version_id: The held version the owner was shown. The plugin may hold a newer one by now.
    """

    def __init__(self, plugin_id: int, version_id: int) -> None:
        self._plugin_id = plugin_id
        self._version_id = version_id

    def release(self, values: OptionValues, *, approve: bool) -> Plugin | None:
        """Keep the owner's approval and ``values``, and activate the update once nothing holds it.

        Returns the plugin as it is then, or ``None`` when it no longer holds that version: nobody saw what another
        one changes.
        """
        with transaction.atomic():
            OwnerLock.for_update_of(Plugin.objects.only("marketplace_name").get(pk=self._plugin_id))
            plugin = Plugin.objects.select_for_update().get(pk=self._plugin_id)
            if plugin.held_version_id != self._version_id:
                return None
            plugin.held_is_approved = plugin.held_is_approved or approve
            if values:
                plugin.held_option_values = {**self._entered(plugin), **values}
            PluginUpdate(plugin).settle(by_admin=True)
        return plugin

    @staticmethod
    def _entered(plugin: Plugin) -> OptionValues:
        """The values entered for the update so far, without the active version's, which may still change."""
        try:
            return plugin.held_option_values or {}
        except DecryptionError:
            return {}


class VersionCleanup:
    """Deletes the versions out of use for long enough that no run started with them is left, and the stored archives
    no version holds."""

    KEPT = timedelta(days=14)
    _DIGEST = re.compile(r"[0-9a-f]{96}")

    def run(self) -> None:
        PluginVersion.objects.mark_retired()
        expired = PluginVersion.objects.filter(retired_at__lte=timezone.now() - self.KEPT)
        for plugin_id in set(expired.values_list("plugin_id", flat=True)):
            with transaction.atomic():
                # A refresh may be making one of them active again.
                Plugin.objects.select_for_update().filter(pk=plugin_id).first()
                expired.filter(plugin_id=plugin_id).unused().delete()
        self._delete_archives()

    def _delete_archives(self) -> None:
        folder = PluginArchive.FOLDER
        if not default_storage.exists(folder):
            return
        held = set(PluginVersion.objects.values_list("archive_digest", flat=True))
        for name in default_storage.listdir(folder)[1]:
            if self._DIGEST.fullmatch(name) and name not in held:
                PluginArchive.delete_unused(name)
