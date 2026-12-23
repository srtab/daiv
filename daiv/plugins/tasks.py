from __future__ import annotations

from typing import Any

from django.tasks import task

from accounts.models import User
from core.constants import TASK_QUEUE_INTERACTIVE
from plugins.services import Fetch, PluginService, ReviewedVersion
from plugins.sources import PluginSource


@task(queue_name=TASK_QUEUE_INTERACTIVE)
def review_plugin_task(user_id: int, fetch_id: str, source: dict[str, str]) -> None:
    """Fetch ``source`` for the review person ``user_id`` waits for."""
    user = User.objects.get(pk=user_id)
    PluginService(user).run_review(Fetch(user_id, fetch_id, PluginSource.from_dict(source)))


@task(queue_name=TASK_QUEUE_INTERACTIVE)
def install_plugin_task(user_id: int, fetch_id: str, reviewed: dict[str, Any]) -> None:
    """Fetch the ``reviewed`` version again and install it for person ``user_id``."""
    user = User.objects.get(pk=user_id)
    version = ReviewedVersion.from_dict(reviewed)
    PluginService(user).run_install(Fetch(user_id, fetch_id, version.source), version)
