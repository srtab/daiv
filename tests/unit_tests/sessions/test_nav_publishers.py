"""Every Run write that moves the running-runs badge must poke the nav readers.

The badge is only as live as its pokes, and the ways a Run's status changes are not
uniform: a create goes through ``save()`` (and so through ``post_save``), but a finish and
a sync's move to RUNNING are guarded ``update``s in ``RunManager``, which fire no signal
and poke for themselves. These tests cover both kinds, because a missed poke is
invisible — the badge just sits on a stale number until the stream's next reconnect.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

import pytest
from notifications.models import RunAudience
from sessions.executor.lock import stale_cutoff
from sessions.models import Run, RunStatus, Session, SessionOrigin


@pytest.fixture
def session(db):
    return Session.objects.create(thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="daiv/api")


def make_run(session, status=RunStatus.QUEUED, trigger_type=SessionOrigin.UI_JOB, **fields) -> Run:
    return Run.objects.create(session=session, status=status, trigger_type=trigger_type, repo_id="daiv/api", **fields)


@pytest.mark.django_db
class TestRunSavePokes:
    def test_a_status_change_pokes(self, session):
        run = make_run(session)
        with patch("core.ui_events.publisher.runs_changed") as publish, TestCase.captureOnCommitCallbacks(execute=True):
            run.status = RunStatus.RUNNING
            run.save(update_fields=["status"])
        publish.assert_called_once()

    def test_creating_a_run_pokes(self, session):
        with patch("core.ui_events.publisher.runs_changed") as publish, TestCase.captureOnCommitCallbacks(execute=True):
            make_run(session, status=RunStatus.RUNNING)
        publish.assert_called_once()

    def test_creating_a_run_that_is_not_running_does_not_poke(self, session):
        """Every path but chat creates a run ``READY``/``QUEUED`` — the most frequent Run
        write there is, and one no reader's count can include. Unlike an update, a create
        has the status in hand, so the gate can be exact instead of a superset."""
        with patch("core.ui_events.publisher.runs_changed") as publish, TestCase.captureOnCommitCallbacks(execute=True):
            make_run(session, status=RunStatus.QUEUED)
        publish.assert_not_called()

    def test_a_save_that_cannot_have_moved_the_status_does_not_poke(self, session):
        run = make_run(session, status=RunStatus.RUNNING)
        with patch("core.ui_events.publisher.runs_changed") as publish, TestCase.captureOnCommitCallbacks(execute=True):
            run.result_summary = "done"
            run.save(update_fields=["result_summary"])
        publish.assert_not_called()

    def test_the_poke_waits_for_the_commit(self, session):
        """A reader recounting before the write landed would send the old number and
        then sit on it — nothing pokes twice."""
        run = make_run(session)
        with patch("core.ui_events.publisher.runs_changed") as publish:
            # `captureOnCommitCallbacks` only fills the list on exit, so the deferred
            # callbacks have to run outside it — the patch stays up around both.
            with TestCase.captureOnCommitCallbacks(execute=False) as callbacks:
                run.status = RunStatus.RUNNING
                run.save(update_fields=["status"])
            publish.assert_not_called()
            for callback in callbacks:
                callback()
            publish.assert_called_once()


@pytest.mark.django_db(transaction=True)
class TestFinishesPoke:
    async def test_finalizing_a_chat_run_pokes(self, session):
        """This is the transition that takes the badge back down after a chat turn."""
        from chat.api.streaming import finalize_chat_run

        run = await Run.objects.acreate(
            session=session, status=RunStatus.RUNNING, trigger_type=SessionOrigin.CHAT, repo_id="daiv/api"
        )
        with patch("core.ui_events.publisher.runs_changed") as publish:
            await finalize_chat_run(run, success=True, usage=None, response_text="ok")
        publish.assert_called_once()

    def test_reaping_orphaned_chat_runs_pokes(self, session):
        """The reaper is what clears a badge left counting a run whose worker was killed."""
        Session.objects.filter(pk=session.pk).update(last_active_at=stale_cutoff() - timedelta(minutes=5))
        make_run(session, status=RunStatus.RUNNING, trigger_type=SessionOrigin.CHAT)
        with patch("core.ui_events.publisher.runs_changed") as publish:
            call_command("sync_stuck_runs")
        publish.assert_called_once()

    def test_a_reaper_pass_with_nothing_to_reap_does_not_poke(self, session):
        with patch("core.ui_events.publisher.runs_changed") as publish:
            call_command("sync_stuck_runs")
        publish.assert_not_called()


@pytest.mark.django_db
class TestNeedsYouPokes:
    """Needs you lists a session's latest run, so every run that appears, moves or goes pokes the session's people."""

    @pytest.fixture
    def people(self, session, member_user, admin_user):
        Session.objects.filter(pk=session.pk).update(user=member_user)
        make_run(session, status=RunStatus.FAILED, user=admin_user)
        return {member_user.pk, admin_user.pk}

    @staticmethod
    def _poked(change) -> set:
        with (
            patch("core.ui_events.publisher.session_changed"),
            patch("core.ui_events.publisher.notifications_changed") as publish,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            change()
        return {c.args[0] for c in publish.call_args_list}

    def test_a_queued_run_pokes_the_owner_and_the_starter_it_supersedes(self, session, people):
        assert self._poked(lambda: make_run(session, status=RunStatus.QUEUED)) == people

    def test_finishing_a_run_pokes(self, session, people):
        run = make_run(session, status=RunStatus.RUNNING)

        assert self._poked(lambda: Run.objects.finish(run, RunStatus.FAILED)) == people

    def test_deleting_a_run_pokes(self, session, people):
        run = make_run(session, status=RunStatus.READY)

        assert self._poked(run.delete) == people

    def test_a_save_that_cannot_have_moved_the_status_does_not_poke(self, session, people):
        run = make_run(session, status=RunStatus.RUNNING)
        run.result_summary = "done"

        assert self._poked(lambda: run.save(update_fields=["result_summary"])) == set()

    def test_a_sync_starting_a_run_does_not_poke(self, session, people):
        run = make_run(session, status=RunStatus.READY)

        assert self._poked(lambda: Run.objects.update_unfinished(run, status=RunStatus.RUNNING)) == set()

    def test_a_newer_run_also_pokes_the_audience_of_the_runs_before_it(self, session, admin_user, service_account):
        Session.objects.filter(pk=session.pk).update(user=service_account)
        asked = make_run(session, status=RunStatus.WAITING_INPUT, user=service_account)
        RunAudience.objects.create(run=asked, user=admin_user, fallback=True)

        poked = self._poked(lambda: make_run(session, status=RunStatus.QUEUED, user=None))

        assert poked == {service_account.pk, admin_user.pk}

    def test_a_delegated_session_does_not_poke(self, session, member_user):
        leg = Session.objects.create(
            thread_id=str(uuid.uuid4()),
            origin=SessionOrigin.DELEGATED_JOB,
            repo_id="daiv/api",
            parent=session,
            user=member_user,
        )

        assert self._poked(lambda: make_run(leg, status=RunStatus.QUEUED, user=member_user)) == set()
