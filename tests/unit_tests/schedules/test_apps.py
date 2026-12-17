from datetime import UTC, datetime, time

from django.core.management.sql import emit_post_migrate_signal
from django.db.utils import OperationalError, ProgrammingError

import pytest

from core.models import SiteConfiguration
from schedules.apps import _on_post_migrate
from schedules.models import Frequency, ScheduledJob


@pytest.mark.django_db
def test_a_migrate_in_a_new_time_zone_moves_the_schedules(member_user, monkeypatch):
    monkeypatch.setenv("DAIV_TIME_ZONE", "Europe/Berlin")
    monkeypatch.setattr("django.utils.timezone.now", lambda: datetime(2026, 12, 10, 12, tzinfo=UTC))
    schedule = ScheduledJob.objects.create(
        user=member_user,
        name="daily",
        prompt="p",
        repos=[{"repo_id": "x/y", "ref": ""}],
        frequency=Frequency.DAILY,
        time=time(9),
        next_run_at=datetime(2026, 12, 11, 9, tzinfo=UTC),
    )

    emit_post_migrate_signal(verbosity=0, interactive=False, db="default")

    schedule.refresh_from_db()
    assert schedule.next_run_at == datetime(2026, 12, 11, 8, tzinfo=UTC)
    assert SiteConfiguration.objects.get(pk=1)._last_time_zone == "Europe/Berlin"


@pytest.mark.parametrize("error", [OperationalError, ProgrammingError])
def test_a_migrate_before_the_tables_exist_leaves_the_move_to_the_dispatcher(monkeypatch, caplog, error):
    def _missing_table(*args, **kwargs):
        raise error("no such table")

    monkeypatch.setattr(ScheduledJob.objects, "follow_time_zone", _missing_table)

    _on_post_migrate(sender=None)

    assert "Tables not ready" in caplog.text
