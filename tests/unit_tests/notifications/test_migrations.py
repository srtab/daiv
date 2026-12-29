from datetime import timedelta
from importlib import import_module

from django.utils import timezone

import pytest

dedup_migration = import_module("notifications.migrations.0007_per_run_notification_dedup")

# State just before 0007 — the widened unique constraint does not exist yet, so duplicate per-run
# rows (which the backfill must delete) can be created.
PRE_DEDUP = "0006_alter_notification_context"


@pytest.fixture
def at_pre_dedup(migrate_from_empty):
    return migrate_from_empty(("notifications", PRE_DEDUP))


def test_dedup_keeps_earliest_per_source_recipient_and_spares_distinct_keys(at_pre_dedup):
    Notification = at_pre_dedup.get_model("notifications", "Notification")
    user = at_pre_dedup.get_model("accounts", "User").objects.create(username="dedup", email="dedup@test.com")

    dup = {"recipient_id": user.pk, "source_type": "sessions.Run", "source_id": "1", "event_type": "job.finished"}
    older = Notification.objects.create(subject="older", body="b", **dup)
    Notification.objects.create(subject="newer", body="b", **dup)
    Notification.objects.filter(pk=older.pk).update(created=timezone.now() - timedelta(hours=1))
    # Shares everything but source_id — dedup keys on the full tuple, so it must survive.
    distinct = Notification.objects.create(
        recipient_id=user.pk,
        source_type="sessions.Run",
        source_id="2",
        event_type="job.finished",
        subject="distinct",
        body="b",
    )

    dedup_migration.dedup_per_run_notifications(at_pre_dedup, None)

    assert set(Notification.objects.values_list("pk", flat=True)) == {older.pk, distinct.pk}


def test_dedup_covers_schedule_finished_too(at_pre_dedup):
    Notification = at_pre_dedup.get_model("notifications", "Notification")
    user = at_pre_dedup.get_model("accounts", "User").objects.create(username="dedup2", email="dedup2@test.com")

    dup = {"recipient_id": user.pk, "source_type": "sessions.Run", "source_id": "7", "event_type": "schedule.finished"}
    keep = Notification.objects.create(subject="keep", body="b", **dup)
    Notification.objects.create(subject="drop", body="b", **dup)
    Notification.objects.filter(pk=keep.pk).update(created=timezone.now() - timedelta(hours=1))

    dedup_migration.dedup_per_run_notifications(at_pre_dedup, None)

    assert list(Notification.objects.values_list("pk", flat=True)) == [keep.pk]
