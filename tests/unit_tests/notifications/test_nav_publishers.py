"""Unread-count pokes: every write that changes unread state must reach the unread badge.

The publish lives on the model methods and ``create_notification`` rather than on the
views that call them, so a future caller can't leave the badge stale. Deferred to
commit in every case — a reader recounting before the row landed would send the old
number and then have nothing to correct it.
"""

from __future__ import annotations

import uuid
from unittest.mock import call, patch

from django.test import TestCase
from django.utils import timezone

import pytest
from allauth.socialaccount.models import SocialAccount
from asgiref.sync import sync_to_async
from notifications.choices import ChannelType
from notifications.models import Notification, RunAudience
from notifications.services import create_notification
from sessions.models import Run, RunStatus, Session, SessionOrigin

from accounts.models import Role, User
from codebase.conf import settings as codebase_settings
from codebase.models import RepositoryAccess, ServiceAccountRepository
from schedules.models import Frequency, ScheduledJob


@pytest.mark.django_db
class TestUnreadPokes:
    def test_creating_a_notification_pokes_its_recipient(self, member_user):
        with patch("core.ui_events.publisher.notifications_changed") as publish:
            with TestCase.captureOnCommitCallbacks(execute=False) as callbacks:
                create_notification(
                    recipient=member_user,
                    event_type="schedule.finished",
                    source_type="sessions.Run",
                    source_id="abc",
                    subject="Subject",
                    body="Body",
                    link_url="/x/",
                    channels=[ChannelType.EMAIL],
                )
            publish.assert_not_called()
            for callback in callbacks:
                callback()
        publish.assert_called_once_with(member_user.pk)

    def test_marking_one_read_pokes(self, member_user, notification):
        with (
            patch("core.ui_events.publisher.notifications_changed") as publish,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            notification.mark_as_read()
        publish.assert_called_once_with(member_user.pk)

    def test_marking_an_already_read_one_does_not_poke(self, member_user, notification):
        notification.mark_as_read()
        with (
            patch("core.ui_events.publisher.notifications_changed") as publish,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            notification.mark_as_read()
        publish.assert_not_called()

    def test_marking_all_read_pokes(self, member_user, notification):
        """The bulk ``.update()`` fires no ``post_save``, and this is the path "Mark all as
        read" takes — the badge clearing depends on it."""
        with (
            patch("core.ui_events.publisher.notifications_changed") as publish,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            Notification.mark_all_read_for(member_user)
        publish.assert_called_once_with(member_user.pk)

    def test_marking_all_read_with_nothing_unread_does_not_poke(self, member_user):
        with (
            patch("core.ui_events.publisher.notifications_changed") as publish,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            Notification.mark_all_read_for(member_user)
        publish.assert_not_called()


def _schedule(user) -> ScheduledJob:
    return ScheduledJob.objects.create(
        user=user, name="Nightly", prompt="p", repos=[{"repo_id": "x/y", "ref": ""}], frequency=Frequency.DAILY
    )


@pytest.mark.django_db
class TestNeedsYouPokes:
    """A schedule that starts or stops failing, is disabled or goes away moves its owner's Needs you."""

    @staticmethod
    def _pokes(change) -> list:
        with (
            patch("core.ui_events.publisher.notifications_changed") as publish,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            change()
        return publish.call_args_list

    def test_recovering_pokes_its_owner(self, member_user):
        schedule = _schedule(member_user)
        schedule.failing_since = timezone.now()
        schedule.save(update_fields=["failing_since"])

        def recover():
            schedule.save(update_fields=["modified", *schedule.clear_dispatch_failure()])

        assert self._pokes(recover) == [call(member_user.pk)]

    def test_disabling_pokes_its_owner(self, member_user):
        schedule = _schedule(member_user)
        schedule.is_enabled = False

        assert self._pokes(lambda: schedule.save(update_fields=["is_enabled"])) == [call(member_user.pk)]

    def test_deleting_a_schedule_pokes_its_owner(self, member_user):
        schedule = _schedule(member_user)

        assert self._pokes(schedule.delete) == [call(member_user.pk)]

    def test_creating_a_schedule_does_not_poke(self, member_user):
        assert self._pokes(lambda: _schedule(member_user)) == []

    def test_a_routine_dispatch_save_does_not_poke(self, member_user):
        schedule = _schedule(member_user)
        schedule.run_count += 1

        def dispatch():
            schedule.save(update_fields=["run_count", "modified", *schedule.clear_dispatch_failure()])

        assert self._pokes(dispatch) == []


@pytest.mark.django_db
class TestServiceAccountPokes:
    """A service account's runs and schedules move the Needs you of the people who hear them, not the account's."""

    @pytest.fixture
    def dora(self, admin_user):
        User.objects.create_user(username="eli", email="eli@test.com", role=Role.ADMIN, is_active=False)
        return User.objects.create_user(username="dora", email="dora@test.com", role=Role.ADMIN)

    @staticmethod
    def _poked(change) -> set:
        with (
            patch("core.ui_events.publisher.notifications_changed") as publish,
            patch("core.ui_events.publisher.session_changed"),
            patch("notifications.signals.classify_run_task"),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            change()
        return {c.args[0] for c in publish.call_args_list}

    @staticmethod
    def _run(user, *, status=RunStatus.RUNNING, prompt="Fix the build") -> Run:
        session = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.API_JOB, repo_id="acme/infra", user=user
        )
        return Run.objects.create(
            session=session,
            status=status,
            trigger_type=SessionOrigin.API_JOB,
            repo_id="acme/infra",
            prompt=prompt,
            user=user,
        )

    def test_its_run_ending_pokes_every_active_admin_it_reaches(self, admin_user, dora, service_account):
        run = self._run(service_account)

        poked = self._poked(lambda: Run.objects.finish(run, RunStatus.FAILED, finished_at=timezone.now()))

        assert poked - {service_account.pk} == {admin_user.pk, dora.pk}

    def test_its_run_ending_pokes_its_subscriber_and_no_admin(self, admin_user, dora, member_user, service_account):
        provider = codebase_settings.CLIENT.value
        SocialAccount.objects.create(user=member_user, provider=provider, uid="uid-member")
        RepositoryAccess.objects.create(
            provider=provider, uid="uid-member", repo_id="acme/infra", access_level="read", synced_at=timezone.now()
        )
        row = ServiceAccountRepository.objects.create(
            service_account=service_account, provider=provider, repo_id="acme/infra"
        )
        row.subscribers.add(member_user)
        run = self._run(service_account)

        poked = self._poked(lambda: Run.objects.finish(run, RunStatus.FAILED, finished_at=timezone.now()))

        assert member_user.pk in poked
        assert not poked & {admin_user.pk, dora.pk}

    @pytest.mark.django_db(transaction=True)
    async def test_its_run_ending_off_the_event_loop_pokes_every_active_admin(self, admin_user, dora, service_account):
        run = await sync_to_async(self._run)(service_account)
        await Run.objects.filter(pk=run.pk).aupdate(muted=True)

        with (
            patch("core.ui_events.publisher.notifications_changed") as publish,
            patch("core.ui_events.publisher.session_changed"),
            patch("notifications.signals.classify_run_task"),
        ):
            assert await Run.objects.afinish(run, RunStatus.FAILED, finished_at=timezone.now()) is True

        assert {admin_user.pk, dora.pk} <= {c.args[0] for c in publish.call_args_list}

    def test_its_retry_pokes_the_people_its_failed_run_reached(self, admin_user, dora, service_account):
        failed = self._run(service_account, status=RunStatus.FAILED)
        RunAudience.objects.create(run=failed, user=dora, fallback=True)

        poked = self._poked(lambda: self._run(service_account, status=RunStatus.QUEUED))

        assert dora.pk in poked
        assert admin_user.pk not in poked

    def test_a_persons_retry_pokes_no_audience(self, dora, member_user, service_account):
        failed = self._run(service_account, status=RunStatus.FAILED)
        RunAudience.objects.create(run=failed, user=dora, fallback=True)

        assert dora.pk not in self._poked(lambda: self._run(member_user, status=RunStatus.QUEUED))

    def test_its_schedule_recovering_pokes_every_active_admin(self, admin_user, dora, service_account):
        schedule = _schedule(service_account)
        schedule.failing_since = timezone.now()
        schedule.save(update_fields=["failing_since"])

        def recover():
            schedule.save(update_fields=["modified", *schedule.clear_dispatch_failure()])

        assert self._poked(recover) == {admin_user.pk, dora.pk}
