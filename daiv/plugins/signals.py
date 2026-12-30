from __future__ import annotations

from functools import partial
from typing import Any

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import Signal, receiver

from plugins.models import PluginVersion
from plugins.storage import PluginArchive

# Sent in the transaction that moves a plugin's active version or saves its settings. Arguments: plugin (Plugin),
# new_server_status (LoadStatus, for the MCP servers it adds), server_statuses (dict[str, LoadStatus], by server name).
plugin_changed = Signal()

# Sent with ``send`` in the transaction that renames a plugin, before its ``plugin_changed``: a receiver that raises
# undoes the rename. Arguments: plugin (Plugin, under its new name), old_name (str).
plugin_renamed = Signal()

# Sent with ``send_robust`` once a version nobody approved is committed, when its hooks may do something new. Arguments:
# plugin (Plugin, on that version), hooks (list[PluginHook], the new and the changed ones, or all of them for
# ``HookChange.FILES``), change (HookChange).
plugin_hooks_changed = Signal()


@receiver(post_delete, sender=PluginVersion, dispatch_uid="plugins.delete_unused_archive")
def delete_unused_archive(sender: type, instance: PluginVersion, **kwargs: Any) -> None:
    """Delete the version's archive once its deletion commits, a deleted account's included."""
    transaction.on_commit(partial(PluginArchive.delete_unused, instance.archive_digest))
