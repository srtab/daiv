from __future__ import annotations

from functools import partial
from typing import Any

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from plugins.models import PluginVersion
from plugins.storage import PluginArchive


@receiver(post_delete, sender=PluginVersion, dispatch_uid="plugins.delete_unused_archive")
def delete_unused_archive(sender: type, instance: PluginVersion, **kwargs: Any) -> None:
    """Delete the version's archive once its deletion commits, a deleted account's included."""
    transaction.on_commit(partial(PluginArchive.delete_unused, instance.archive_digest))
