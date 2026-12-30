"""Tells a plugin's owner about hooks that start to run, or may do something else, without the owner's approval."""

from __future__ import annotations

from collections import Counter
from functools import partial
from typing import TYPE_CHECKING

from django.db import transaction

from plugins.hooks import HookChange
from plugins.models import Plugin
from plugins.signals import plugin_hooks_changed

if TYPE_CHECKING:
    from collections.abc import Sequence

    from plugins.hooks import PluginHook
    from plugins.models import PluginVersion


class HookAnnouncement:
    """Announces the hooks of a plugin's new active version, once the transaction that stores it commits.

    Args:
        plugin: The plugin, on its new version.
        old_version: The version it ran before.
    """

    def __init__(self, plugin: Plugin, old_version: PluginVersion) -> None:
        self._plugin = plugin
        self._version = plugin.active_version
        self._old_version = old_version

    def of_update(self) -> None:
        if added := self._added():
            self._send(added, HookChange.DECLARED)
        elif self._version.archive_digest != self._old_version.archive_digest:
            self._send(self._version.manifest.hooks, HookChange.FILES)

    def of_release(self) -> None:
        self._send(self._added(), HookChange.RELEASE)

    def _added(self) -> list[PluginHook]:
        """The hooks that are new or changed."""
        return list((Counter(self._version.manifest.hooks) - Counter(self._old_version.manifest.hooks)).elements())

    def _send(self, hooks: Sequence[PluginHook], change: HookChange) -> None:
        if hooks:
            send = partial(
                plugin_hooks_changed.send_robust, sender=Plugin, plugin=self._plugin, hooks=hooks, change=change
            )
            transaction.on_commit(send, robust=True)
