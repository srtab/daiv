from __future__ import annotations

from dataclasses import asdict

from django.tasks import task

from crontask import cron

from accounts.models import User
from core.constants import TASK_QUEUE_INTERACTIVE
from core.models import LoadStatus
from core.utils import locked_task
from plugins.conf import settings
from plugins.marketplace_updates import MarketplacePluginRefresh
from plugins.marketplaces import MarketplaceRefresh, MarketplaceService
from plugins.models import Marketplace, Plugin
from plugins.services import Fetch, PluginService, ReviewedVersion
from plugins.updates import SourceKey, SourceRefresh, VersionCleanup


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


@task(queue_name=TASK_QUEUE_INTERACTIVE)
def add_marketplace_task(user_id: int, fetch_id: str) -> None:
    """Fetch what ``fetch_id`` names and add it as a marketplace for admin ``user_id``."""
    if (taken := Fetch.take(user_id, fetch_id)) is None:
        return
    fetch, _ = taken
    MarketplaceService(User.objects.get(pk=user_id)).run_add(fetch)


@cron(settings.REFRESH_CRON)
@task
@locked_task()
def refresh_plugins_cron_task() -> None:
    """Queue a refresh of each source that installed plugins follow and of each marketplace, which queues its plugins',
    and delete the versions out of use."""
    for key in SourceKey.all():
        refresh_source_task.enqueue(**asdict(key))
    for plugin_id in Plugin.objects.of_fixed_marketplaces().values_list("pk", flat=True):
        refresh_marketplace_plugin_task.enqueue(plugin_id=plugin_id)
    for marketplace_id in Marketplace.objects.refreshable().values_list("pk", flat=True):
        refresh_marketplace_task.enqueue(marketplace_id=marketplace_id)
    VersionCleanup().run()


@task(dedup=True, dedup_successful=False)
@locked_task(
    key="{url} {ref} {subdirectory} {repository_platform} {repository_id}",
    blocking=True,
    timeout=settings.FETCH_TIMEOUT_SECONDS + 300,
)
def refresh_source_task(url: str, ref: str, subdirectory: str, repository_platform: str, repository_id: str) -> None:
    """Bring the plugins that follow one source to its latest commit. A second refresh of the source waits for the
    first."""
    SourceRefresh(SourceKey(url, ref, subdirectory, repository_platform, repository_id)).run()


@task(dedup=True, dedup_successful=False)
@locked_task(key="{marketplace_id}", blocking=True, timeout=settings.FETCH_TIMEOUT_SECONDS + 300)
def refresh_marketplace_task(marketplace_id: int) -> None:
    """Bring one marketplace's listing to its source's latest commit. A second refresh of it waits for the first."""
    MarketplaceRefresh(marketplace_id).run()


@task(dedup=True, dedup_successful=False)
@locked_task(key="{plugin_id}", blocking=True, timeout=settings.FETCH_TIMEOUT_SECONDS + 300)
def refresh_marketplace_plugin_task(plugin_id: int) -> None:
    """Bring one plugin to what its marketplace lists. A second refresh of it waits for the first."""
    MarketplacePluginRefresh(plugin_id).run()


@task
def refresh_marketplace_then_plugin_task(plugin_id: int) -> None:
    """Refresh the marketplace plugin ``plugin_id`` was installed from, then the plugin, each once any other refresh of
    it has ended."""
    marketplace_id = Plugin.objects.filter(pk=plugin_id).values_list("marketplace_id", flat=True).first()
    if marketplace_id is not None:
        refresh_marketplace_task.func(marketplace_id)
    refresh_marketplace_plugin_task.func(plugin_id)
