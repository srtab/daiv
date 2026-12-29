from __future__ import annotations

from functools import partial
from typing import Any

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from skills.models import Skill
from skills.storage import SkillArchive


@receiver(post_delete, sender=Skill, dispatch_uid="skills.delete_unused_archive")
def delete_unused_archive(sender: type, instance: Skill, **kwargs: Any) -> None:
    """Delete the skill's ZIP once its deletion commits, a deleted account's included."""
    if instance.archive_digest:
        transaction.on_commit(partial(SkillArchive.delete_unused, instance.archive_digest))
