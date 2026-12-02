import uuid
from datetime import UTC, datetime, time
from unittest.mock import patch

import pytest
from notifications.choices import ChannelType, EventType
from notifications.models import Notification, UserChannelBinding
from notifications.signals import classify_on_run_finished
from sessions.models import EventKind, EventState, Run, RunStatus, SessionOrigin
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
