import logging
from datetime import timedelta

from django.tasks import task
from django.utils import timezone

from crontask import cron
from oauth2_provider.models import Application

logger = logging.getLogger("daiv.mcp_api")


@cron("30 3 * * *")
@task
def prune_unused_oauth_clients_cron_task():
    """
    Delete the clients open registration created more than 30 days ago that never obtained a token.

    Clients with an owner were not created by open registration and are kept.
    """
    _, deleted = Application.objects.filter(
        user__isnull=True,
        created__lt=timezone.now() - timedelta(days=30),
        accesstoken__isnull=True,
        refreshtoken__isnull=True,
    ).delete()
    if count := deleted.get(Application._meta.label, 0):
        logger.info("Pruned %d OAuth client(s) that never obtained a token", count)
