from __future__ import annotations

from django.tasks import task

from accounts.models import User
from core.constants import TASK_QUEUE_INTERACTIVE
from plugins.services import Fetch, PluginService, ReviewedVersion
from plugins.sources import GitSource


@task(queue_name=TASK_QUEUE_INTERACTIVE)
def review_plugin_task(user_id: int, fetch_id: str, source: dict[str, str]) -> None:
    """Fetch ``source`` for the review person ``user_id`` waits for."""
    user = User.objects.get(pk=user_id)
    PluginService(user).run_review(Fetch(user_id, fetch_id, GitSource(**source)))


@task(queue_name=TASK_QUEUE_INTERACTIVE)
def install_plugin_task(
    user_id: int, fetch_id: str, source: dict[str, str], commit: str, archive_digest: str, manifest_digest: str
) -> None:
    """Fetch the reviewed ``commit`` again and install it for person ``user_id``."""
    user = User.objects.get(pk=user_id)
    reviewed = ReviewedVersion(GitSource(**source), commit, archive_digest, manifest_digest)
    PluginService(user).run_install(Fetch(user_id, fetch_id, reviewed.source), reviewed)
