import uuid
from unittest.mock import AsyncMock, patch

from django.db import DatabaseError
from django.urls import reverse
from django.utils import timezone

import pytest
from notifications.choices import EventType
from notifications.models import Notification
from notifications.policy import (
    SOURCE_BATCH,
    notification_source_for_inbox_pause,
    notification_source_for_run,
    notification_source_for_schedule_failure,
)
from sessions.hydration import HydratedThread
from sessions.models import Run, RunStatus, Session, SessionOrigin

from schedules.models import Frequency, ScheduledJob


@pytest.fixture(autouse=True)
def _no_hydration():
    with patch(
        "sessions.page_state.ahydrate_thread", AsyncMock(return_value=HydratedThread([], False, None, None, None))
    ):
        yield


def _session(user) -> Session:
    session = Session.objects.create(thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="g/p", user=user)
    Run.objects.create(
        session=session, status=RunStatus.SUCCESSFUL, trigger_type=SessionOrigin.UI_JOB, repo_id="g/p", user=user
    )
    return session


def _schedule(user) -> ScheduledJob:
    return ScheduledJob.objects.create(
        user=user,
        name="Nightly",
        prompt="p",
        repos=[{"repo_id": "g/p", "ref": ""}],
        frequency=Frequency.DAILY,
        time="09:00",
        failing_since=timezone.now(),
    )


def _notify(user, source_type: str, source_id: str, event_type: str = EventType.JOB_FINISHED) -> Notification:
    return Notification.objects.create(
        recipient=user,
        event_type=event_type,
        source_type=source_type,
        source_id=source_id,
        subject="s",
        body="b",
        link_url="/",
    )


def _about_run(user, session: Session) -> Notification:
    return _notify(user, *notification_source_for_run(session.runs.get(), total=1))


def _unread(*notifications: Notification) -> list[bool]:
    return [Notification.objects.get(pk=n.pk).read_at is None for n in notifications]


def _session_url(session: Session) -> str:
    return reverse("session_detail", kwargs={"thread_id": session.pk})


@pytest.mark.django_db
class TestSessionVisit:
    def test_opening_a_session_reads_its_notifications(self, member_client, member_user):
        session = _session(member_user)
        about_run = _about_run(member_user, session)
        paused = _notify(member_user, *notification_source_for_inbox_pause(session, str(uuid.uuid4())))
        elsewhere = _about_run(member_user, _session(member_user))

        response = member_client.get(_session_url(session))

        assert response.status_code == 200
        assert _unread(about_run, paused, elsewhere) == [False, False, True]

    def test_a_teammate_opening_your_session_leaves_yours_unread(self, admin_client, admin_user, member_user):
        session = _session(member_user)
        yours = _about_run(member_user, session)
        theirs = _about_run(admin_user, session)

        admin_client.get(_session_url(session))

        assert _unread(yours, theirs) == [True, False]

    def test_a_notification_after_the_visit_stays_unread(self, member_client, member_user):
        session = _session(member_user)
        _about_run(member_user, session)
        member_client.get(_session_url(session))

        later = _notify(member_user, *notification_source_for_inbox_pause(session, str(uuid.uuid4())))

        assert _unread(later) == [True]

    def test_a_failed_mark_does_not_break_the_page(self, member_client, member_user, caplog):
        session = _session(member_user)
        about_run = _about_run(member_user, session)

        with patch.object(Notification, "mark_read_matching", side_effect=DatabaseError("gone")):
            response = member_client.get(_session_url(session))

        assert response.status_code == 200
        assert _unread(about_run) == [True]
        assert "Failed to mark" in caplog.text

    def test_visiting_pokes_the_badge_only_when_something_was_read(
        self, member_client, member_user, django_capture_on_commit_callbacks
    ):
        session = _session(member_user)
        with (
            patch("core.ui_events.publisher.notifications_changed") as publish,
            django_capture_on_commit_callbacks(execute=True),
        ):
            member_client.get(_session_url(session))
        publish.assert_not_called()

        _about_run(member_user, session)
        with (
            patch("core.ui_events.publisher.notifications_changed") as publish,
            django_capture_on_commit_callbacks(execute=True),
        ):
            member_client.get(_session_url(session))
        publish.assert_called_once_with(member_user.pk)


@pytest.mark.django_db
class TestBatchVisit:
    @pytest.mark.parametrize("headers", [{}, {"HX-Request": "true"}])
    def test_opening_a_batch_reads_its_rollup(self, member_client, member_user, headers):
        batch_id = uuid.uuid4()
        rollup = _notify(member_user, SOURCE_BATCH, str(batch_id), EventType.JOB_BATCH_FINISHED)
        other = _notify(member_user, SOURCE_BATCH, str(uuid.uuid4()), EventType.JOB_BATCH_FINISHED)

        response = member_client.get(reverse("session_list"), {"batch": str(batch_id)}, headers=headers)

        assert response.status_code == 200
        assert _unread(rollup, other) == [False, True]

    def test_a_malformed_batch_marks_nothing(self, member_client, member_user):
        rollup = _notify(member_user, SOURCE_BATCH, str(uuid.uuid4()), EventType.JOB_BATCH_FINISHED)

        response = member_client.get(reverse("session_list"), {"batch": "not-a-uuid"})

        assert response.status_code == 200
        assert _unread(rollup) == [True]


@pytest.mark.django_db
class TestScheduleVisit:
    def test_opening_a_schedule_reads_its_dispatch_failure(self, member_client, member_user):
        schedule = _schedule(member_user)
        failure = _notify(member_user, *notification_source_for_schedule_failure(schedule))
        elsewhere = _notify(member_user, *notification_source_for_schedule_failure(_schedule(member_user)))

        response = member_client.get(reverse("schedule_update", kwargs={"pk": schedule.pk}))

        assert response.status_code == 200
        assert _unread(failure, elsewhere) == [False, True]
