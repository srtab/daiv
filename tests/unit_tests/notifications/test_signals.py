import uuid
from datetime import UTC, datetime, time
from unittest.mock import AsyncMock, patch

from django.db import DatabaseError
from django.urls import reverse
from django.utils import timezone

import pytest
from notifications.choices import ChannelType, EventType
from notifications.models import Notification, UserChannelBinding
from notifications.policy import (
    SOURCE_BATCH,
    notification_source_for_inbox_pause,
    notification_source_for_run,
    notification_source_for_schedule_failure,
)
from notifications.signals import classify_on_run_finished
from sessions.hydration import HydratedThread
from sessions.models import EventKind, EventState, Run, RunStatus, Session, SessionOrigin
from sessions.signal_defs import run_ended, run_finished, watch_exhausted

from accounts.models import User
from schedules.models import DispatchError, Frequency, ScheduledJob
from schedules.signals import schedule_dispatch_failed
from tests.unit_tests.sessions.conftest import make_run
from tests.unit_tests.sessions.inbox.conftest import make_event


@pytest.mark.django_db
class TestUserBindingSeeder:
    def test_creates_email_binding_on_user_create(self):
        user = User.objects.create_user(
            username="new",
            email="new@test.com",
            password="x",  # noqa: S106
        )
        assert UserChannelBinding.objects.filter(user=user, channel_type=ChannelType.EMAIL).count() == 1

        binding = UserChannelBinding.objects.get(user=user, channel_type=ChannelType.EMAIL)
        assert binding.address == "new@test.com"
        assert binding.is_verified is True
        assert binding.verified_at is not None

    def test_updates_binding_on_email_change(self):
        user = User.objects.create_user(
            username="u",
            email="a@test.com",
            password="x",  # noqa: S106
        )
        user.email = "b@test.com"
        user.save()

        binding = UserChannelBinding.objects.get(user=user, channel_type=ChannelType.EMAIL)
        assert binding.address == "b@test.com"

    def test_idempotent_on_repeated_save_same_email(self):
        user = User.objects.create_user(
            username="u",
            email="a@test.com",
            password="x",  # noqa: S106
        )
        user.name = "New Name"
        user.save()
        assert UserChannelBinding.objects.filter(user=user, channel_type=ChannelType.EMAIL).count() == 1

    def test_skips_user_without_email(self):
        user = User.objects.create_user(
            username="noemail",
            email="",
            password="x",  # noqa: S106
        )
        assert UserChannelBinding.objects.filter(user=user, channel_type=ChannelType.EMAIL).count() == 0


@pytest.mark.django_db
class TestOnWatchExhausted:
    def _send(self, ownership):
        watch_exhausted.send(
            sender=type(ownership),
            ownership=ownership,
            session=ownership.session,
            failing_jobs=["tests"],
            pipeline_url="https://example.com/p/100",
            sha="abc123",
        )

    def test_the_owner_is_told_the_watch_gave_up(self, watch_ownership, member_user):
        self._send(watch_ownership)

        notification = Notification.objects.get()
        assert notification.event_type == EventType.PIPELINE_WATCH_EXHAUSTED
        assert notification.recipient == member_user

    def test_a_failing_emitter_is_logged_not_raised(self, watch_ownership, caplog):
        with patch("notifications.signals.emit_watch_exhausted", side_effect=RuntimeError("channel down")):
            self._send(watch_ownership)

        assert f"on_watch_exhausted: unexpected error for thread_id={watch_ownership.session_id}" in caplog.text


@pytest.mark.django_db
class TestOnScheduleDispatchFailed:
    @pytest.fixture
    def failing_schedule(self, member_user):
        return ScheduledJob.objects.create(
            user=member_user,
            name="daily",
            prompt="p",
            repos=[{"repo_id": "acme/repo", "ref": ""}],
            frequency=Frequency.DAILY,
            time=time(9, 0),
            failing_since=datetime(2026, 10, 1, 8, 30, tzinfo=UTC),
            dispatch_error=DispatchError.REPO_ACCESS_DENIED,
            dispatch_error_repo_ids=["acme/repo"],
        )

    def test_the_owner_is_told_the_schedule_cannot_run(self, failing_schedule, member_user):
        schedule_dispatch_failed.send(sender=ScheduledJob, schedule_pk=failing_schedule.pk)

        notification = Notification.objects.get()
        assert notification.event_type == EventType.SCHEDULE_DISPATCH_FAILED
        assert notification.recipient == member_user

    def test_a_failing_emitter_is_logged_not_raised(self, failing_schedule, caplog):
        with patch("notifications.signals.emit_schedule_dispatch_failed", side_effect=RuntimeError("render failed")):
            schedule_dispatch_failed.send(sender=ScheduledJob, schedule_pk=failing_schedule.pk)

        assert f"on_schedule_dispatch_failed: unexpected error for schedule={failing_schedule.pk}" in caplog.text


@pytest.mark.django_db
class TestClassifyOnRunFinished:
    """The gated ``classify_on_run_finished`` receiver (Story 1.3, AC1)."""

    def _schedule_run(self, *, status=RunStatus.SUCCESSFUL, **kwargs):
        return make_run(session_id=str(uuid.uuid4()), status=status, trigger_type=SessionOrigin.SCHEDULE, **kwargs)

    def test_enqueues_for_scheduled_terminal_run(self):
        run = self._schedule_run(status=RunStatus.SUCCESSFUL)
        with patch("notifications.signals.classify_run_task") as task_mock:
            classify_on_run_finished(sender=Run, run=run)
        task_mock.enqueue.assert_called_once_with(str(run.pk))

    def test_enqueues_for_failed_scheduled_run(self):
        run = self._schedule_run(status=RunStatus.FAILED)
        with patch("notifications.signals.classify_run_task") as task_mock:
            classify_on_run_finished(sender=Run, run=run)
        task_mock.enqueue.assert_called_once_with(str(run.pk))

    def test_enqueues_for_webhook_and_prompt_driven_origins(self):
        for origin in (
            SessionOrigin.ISSUE_WEBHOOK,
            SessionOrigin.MR_WEBHOOK,
            SessionOrigin.API_JOB,
            SessionOrigin.MCP_JOB,
            SessionOrigin.UI_JOB,
            SessionOrigin.PIPELINE_WEBHOOK,
        ):
            run = make_run(session_id=str(uuid.uuid4()), status=RunStatus.SUCCESSFUL, trigger_type=origin)
            with patch("notifications.signals.classify_run_task") as task_mock:
                classify_on_run_finished(sender=Run, run=run)
            task_mock.enqueue.assert_called_once_with(str(run.pk))

    def test_skips_a_run_its_requeue_made_ineligible(self):
        run = self._schedule_run(status=RunStatus.FAILED, classify_eligible=False)
        with patch("notifications.signals.classify_run_task") as task_mock:
            classify_on_run_finished(sender=Run, run=run)
        task_mock.enqueue.assert_not_called()

    def test_skips_chat_trigger(self):
        run = make_run(session_id=str(uuid.uuid4()), status=RunStatus.SUCCESSFUL, trigger_type=SessionOrigin.CHAT)
        with patch("notifications.signals.classify_run_task") as task_mock:
            classify_on_run_finished(sender=Run, run=run)
        task_mock.enqueue.assert_not_called()

    def test_a_failed_run_that_never_started_still_classifies(self):
        """It still deserves a ``failed`` envelope + failure notification."""
        run = self._schedule_run(status=RunStatus.FAILED)
        with patch("notifications.signals.classify_run_task") as task_mock:
            classify_on_run_finished(sender=Run, run=run, skip_dispatch=True, never_started=True)
        task_mock.enqueue.assert_called_once_with(str(run.pk))

    def test_skips_non_terminal_status(self):
        run = self._schedule_run(status=RunStatus.RUNNING)
        with patch("notifications.signals.classify_run_task") as task_mock:
            classify_on_run_finished(sender=Run, run=run)
        task_mock.enqueue.assert_not_called()

    def test_enqueues_for_waiting_input_run(self):
        run = self._schedule_run(status=RunStatus.WAITING_INPUT)
        with patch("notifications.signals.classify_run_task") as task_mock:
            classify_on_run_finished(sender=Run, run=run)
        task_mock.enqueue.assert_called_once_with(str(run.pk))

    def test_a_chat_run_a_ci_failure_also_woke_classifies_when_it_ends(self):
        """A drain run led by a queued chat message still owes the owner its CI outcome (FR-018)."""
        run = make_run(session_id=str(uuid.uuid4()), status=RunStatus.SUCCESSFUL, trigger_type=SessionOrigin.CHAT)
        make_event(run.session, EventKind.CI_FAILED, run=run, state=EventState.HANDLED, wake=True)
        with patch("notifications.signals.classify_run_task") as task_mock:
            run_ended.send(sender=Run, run=run)
        task_mock.enqueue.assert_called_once_with(str(run.pk))

    def test_a_chat_run_no_ci_failure_woke_is_left_unclassified(self):
        run = make_run(session_id=str(uuid.uuid4()), status=RunStatus.SUCCESSFUL, trigger_type=SessionOrigin.CHAT)
        make_event(run.session, EventKind.CI_FAILED, run=run, state=EventState.HANDLED, wake=False)
        with patch("notifications.signals.classify_run_task") as task_mock:
            run_ended.send(sender=Run, run=run)
        task_mock.enqueue.assert_not_called()

    def test_never_raises_on_enqueue_failure(self):
        run = self._schedule_run(status=RunStatus.SUCCESSFUL)
        with patch("notifications.signals.classify_run_task") as task_mock:
            task_mock.enqueue.side_effect = RuntimeError("broker down")
            classify_on_run_finished(sender=Run, run=run)  # must not raise
        # The enqueue was actually attempted (and its failure swallowed) — not skipped by an early gate.
        task_mock.enqueue.assert_called_once_with(str(run.pk))

    def test_wired_to_run_finished_signal(self):
        """apps.ready() must register the receiver on the run_finished signal."""
        run = self._schedule_run(status=RunStatus.SUCCESSFUL)
        with patch("notifications.signals.classify_run_task") as task_mock:
            run_finished.send(sender=Run, run=run)
        task_mock.enqueue.assert_called_once_with(str(run.pk))


@pytest.fixture
def no_hydration():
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
@pytest.mark.usefixtures("no_hydration")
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
