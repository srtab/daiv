from django.core.management import call_command
from django.tasks import task

from crontask import cron


@cron("0 0 * * *")  # every day at midnight
@task
def prune_db_task_results_cron_task():
    """
    Prune database task results every day at midnight, on every queue: the command's default prunes only ``default``.
    """
    call_command("prune_db_task_results", queue_name="*")  # noqa: S106
