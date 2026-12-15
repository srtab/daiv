from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.db import IntegrityError, transaction
from django.urls import reverse

import pytest
from notifications.choices import EventType
from notifications.models import Notification
from notifications.policy import SOURCE_USER
from notifications.service_account_notifiers import emit_default_model_refused, emit_key_expiry
from notifications.services import notify

from accounts.models import APIKey, Role, User

pytestmark = pytest.mark.django_db

FAILING_SINCE = datetime(2026, 12, 12, 9, 14, tzinfo=UTC)
SUBJECT = "RT can't run: its default model is unavailable"
BODY = (
    "DAIV refused a new job from RT: its default model, off:model-x, is no longer available, and the job named none. "
    "RT's new jobs that name no model fail until you pick another model or go back to the default."
)


@pytest.fixture
def admins(admin_user):
    """The active admins, admin and dora; ivo is an inactive admin."""
    User.objects.create_user(username="ivo", email="ivo@test.com", role=Role.ADMIN, is_active=False)
    return [admin_user, User.objects.create_user(username="dora", email="dora@test.com", role=Role.ADMIN)]


@pytest.fixture
def failing(service_account):
    User.objects.filter(pk=service_account.pk).update(
        default_agent_model="off:model-x", default_model_failing_since=FAILING_SINCE
    )
    return service_account


def _emit(account):
    emit_default_model_refused(account.pk, "off:model-x")


def test_every_active_admin_is_told_once_per_streak(failing, admins, member_user):
    _emit(failing)
    _emit(failing)

    notifications = list(Notification.objects.select_related("recipient"))
    assert sorted(n.recipient.username for n in notifications) == ["admin", "dora"]
    for notification in notifications:
        assert (notification.subject, notification.body) == (SUBJECT, BODY)
        assert notification.link_url == reverse("service_account_detail", args=[failing.pk])
        assert (notification.source_type, notification.source_id) == (
            SOURCE_USER,
            f"{failing.pk}:{FAILING_SINCE.isoformat()}",
        )
        assert notification.event_type == EventType.SERVICE_ACCOUNT_MODEL_REFUSED
        assert notification.context == {
            "status_tone": "failure",
            "status_label": "Can't run",
            "account": "RT",
            "model": "off:model-x",
        }


def test_a_new_streak_notifies_again(failing, admins):
    _emit(failing)
    User.objects.filter(pk=failing.pk).update(default_model_failing_since=datetime(2026, 12, 14, tzinfo=UTC))

    _emit(failing)

    assert Notification.objects.filter(recipient=admins[0]).count() == 2


def test_a_notice_lost_to_an_error_goes_out_on_the_next_refusal(failing, admins):
    lost = {admins[0].pk}

    def flaky(*, recipient, **kwargs):
        if recipient.pk in lost:
            lost.discard(recipient.pk)
            raise RuntimeError("smtp down")
        return notify(recipient=recipient, **kwargs)

    with patch("notifications.run_notifiers.notify", side_effect=flaky):
        _emit(failing)
        told_first = sorted(Notification.objects.values_list("recipient__username", flat=True))
        _emit(failing)

    assert told_first == ["dora"]
    assert sorted(Notification.objects.values_list("recipient__username", flat=True)) == ["admin", "dora"]


def test_a_second_row_per_admin_and_streak_is_refused_by_the_database(failing, admins):
    _emit(failing)
    row = Notification.objects.get(recipient=admins[0])

    with (
        pytest.raises(IntegrityError, match="notif_unique_per_source_recipient|UNIQUE constraint failed"),
        transaction.atomic(),
    ):
        Notification.objects.create(
            recipient=admins[0],
            event_type=row.event_type,
            source_type=row.source_type,
            source_id=row.source_id,
            subject="s",
            body="b",
            link_url="/",
        )


@pytest.mark.parametrize(
    "fields", [{"is_active": False}, {"default_model_failing_since": None}], ids=["inactive", "streak-ended"]
)
def test_an_account_that_can_run_or_is_off_tells_no_one(failing, admins, fields):
    User.objects.filter(pk=failing.pk).update(**fields)

    _emit(failing)

    assert not Notification.objects.exists()


def test_a_person_or_a_missing_account_tells_no_one(admins, member_user):
    emit_default_model_refused(member_user.pk, "off:model-x")
    emit_default_model_refused(999_999, "off:model-x")

    assert not Notification.objects.exists()


@pytest.mark.parametrize(
    ("now", "event_type"),
    [
        (FAILING_SINCE - timedelta(days=1), EventType.SERVICE_ACCOUNT_KEY_EXPIRING),
        (FAILING_SINCE, EventType.SERVICE_ACCOUNT_KEY_EXPIRED),
    ],
    ids=["expiring", "expired"],
)
def test_a_second_key_alert_per_admin_and_stage_is_refused_by_the_database(service_account, admins, now, event_type):
    _, prefix, hashed = APIKey.objects.key_generator.generate()
    key = APIKey.objects.create(
        user=service_account, name="RT production", prefix=prefix, hashed_key=hashed, expires_at=FAILING_SINCE
    )
    emit_key_expiry(key, now)
    row = Notification.objects.get(recipient=admins[0])

    assert row.event_type == event_type
    with (
        pytest.raises(IntegrityError, match="notif_unique_per_source_recipient|UNIQUE constraint failed"),
        transaction.atomic(),
    ):
        Notification.objects.create(
            recipient=admins[0],
            event_type=row.event_type,
            source_type=row.source_type,
            source_id=row.source_id,
            subject="s",
            body="b",
            link_url="/",
        )
