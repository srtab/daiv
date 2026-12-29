import logging

from django.apps import AppConfig
from django.db.utils import OperationalError, ProgrammingError
from django.utils.translation import gettext_lazy as _

logger = logging.getLogger("daiv.schedules")


def _on_post_migrate(sender, **kwargs):
    from schedules.models import ScheduledJob

    try:
        ScheduledJob.objects.follow_time_zone()
    except OperationalError, ProgrammingError:
        logger.warning("Tables not ready; the schedules follow the time zone at the dispatcher's next pass.")


class SchedulesConfig(AppConfig):
    name = "schedules"
    verbose_name = _("Schedules")

    def ready(self) -> None:
        from django.db.models.signals import post_migrate

        import schedules.receivers  # noqa: F401

        post_migrate.connect(_on_post_migrate, sender=self)
