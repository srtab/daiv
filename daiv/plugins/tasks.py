from __future__ import annotations

from django.tasks import task

from accounts.models import User
from core.constants import TASK_QUEUE_INTERACTIVE
from core.models import LoadStatus
from plugins.services import Fetch, PluginService, ReviewedVersion


@task(queue_name=TASK_QUEUE_INTERACTIVE)
def review_plugin_task(user_id: int, fetch_id: str) -> None:
    """Fetch what ``fetch_id`` names for the review person ``user_id`` waits for."""
    if (taken := Fetch.take(user_id, fetch_id)) is None:
        return
    fetch, _ = taken
    PluginService(User.objects.get(pk=user_id)).run_review(fetch)


@task(queue_name=TASK_QUEUE_INTERACTIVE)
def install_plugin_task(user_id: int, fetch_id: str) -> None:
    """Fetch the reviewed version ``fetch_id`` names again and install it for person ``user_id``."""
    if (taken := Fetch.take(user_id, fetch_id)) is None:
        return
    fetch, state = taken
    status = LoadStatus(state.get("load_status", LoadStatus.ACTIVE))
    service = PluginService(User.objects.get(pk=user_id))
    service.run_install(fetch, ReviewedVersion.from_dict(state["reviewed"]), status, Fetch.option_values(state))
