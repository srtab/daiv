import uuid
from datetime import datetime, time, timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import pytest
from notifications.choices import EnvelopeStatus
from notifications.models import RunEnvelope
from notifications.needs_you import INBOX_LIMIT, home_inbox, needs_you_count, needs_you_items
from sessions.models import Run, RunStatus, Session, SessionOrigin


def _local_noon(days_ago: int) -> datetime:
    return timezone.make_aware(datetime.combine(timezone.localdate() - timedelta(days=days_ago), time(12)))


def _session(user, origin, *, status=RunStatus.SUCCESSFUL, envelope=None, days_ago=0, **session_fields) -> Session:
    at = _local_noon(days_ago)
    session = Session.objects.create(
        thread_id=str(uuid.uuid4()), origin=origin, repo_id="daiv/test", user=user, title="Task", **session_fields
    )
    run = Run.objects.create(session=session, status=status, trigger_type=origin, repo_id="daiv/test", user=user)
    Run.objects.filter(pk=run.pk).update(created_at=at, finished_at=at)
    Session.objects.filter(pk=session.pk).update(last_active_at=at)
    if envelope is not None:
        RunEnvelope.objects.create(run=run, status=envelope)
    return session


@pytest.mark.django_db
class TestCount:
    def test_count_matches_the_items(self, member_user):
        _session(member_user, SessionOrigin.CHAT, status=RunStatus.WAITING_INPUT)
        _session(member_user, SessionOrigin.UI_JOB, status=RunStatus.FAILED)
        _session(member_user, SessionOrigin.UI_JOB, envelope=EnvelopeStatus.FOUND_ISSUES)

        assert needs_you_count(member_user) == len(needs_you_items(member_user)) == 3

    def test_items_are_not_capped(self, member_user):
        for days_ago in range(INBOX_LIMIT + 2):
            _session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED, days_ago=days_ago)

        assert len(needs_you_items(member_user)) == INBOX_LIMIT + 2
        assert len(home_inbox(member_user)["items"]) == INBOX_LIMIT

    def test_count_takes_a_fixed_number_of_queries(self, member_user):
        _session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        with CaptureQueriesContext(connection) as one:
            needs_you_count(member_user)
        for _ in range(5):
            _session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        with CaptureQueriesContext(connection) as six:
            needs_you_count(member_user)

        assert len(six) == len(one) <= 4
