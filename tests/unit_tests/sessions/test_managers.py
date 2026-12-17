import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.db.models import Q
from django.test import TestCase
from django.utils import timezone

import pytest
from allauth.socialaccount.models import SocialAccount
from asgiref.sync import sync_to_async
from django_tasks_db.models import DBTaskResult
from sessions.executor.lock import DeadWorkerError
from sessions.inbox.merge_request_jobs import (
    NOT_STARTED_ACCESS_DENIED,
    NOT_STARTED_BRANCH_GONE,
    NOT_STARTED_CLOSED,
    NOT_STARTED_MERGED,
)
from sessions.legs import NOT_RUN_LABELS
from sessions.models import (
    Run,
    RunArtifact,
    RunStatus,
    Session,
    SessionOrigin,
    SessionRepository,
    SessionStatus,
    SessionSubmodule,
    SpendRecord,
    SpendTask,
)
from sessions.signal_defs import run_ended, run_finished

from accounts.models import Role, User
from codebase.base import GitPlatform
from codebase.models import RepositoryCatalog, ServiceAccountRepository
from core import worker_liveness
from core.constants import CANCELLED_BY_COORDINATOR_MESSAGE
from schedules.models import ScheduledJob
from tests.unit_tests.sessions.conftest import grant_access, grant_read_access, hold_slot, make_task_result, subscribe


def _create_run(*, status: str = RunStatus.RUNNING, trigger_type: str = SessionOrigin.PIPELINE_WEBHOOK) -> Run:
    session = Session.objects.create(thread_id=str(uuid.uuid4()), origin=trigger_type, repo_id="acme/api")
    return Run.objects.create(session=session, trigger_type=trigger_type, repo_id="acme/api", status=status)


@pytest.mark.django_db
class TestFinish:
    def test_it_writes_the_status_and_fields_and_updates_the_instance(self, run_finished_spy, badge):
        run = _create_run()

        with TestCase.captureOnCommitCallbacks(execute=True):
            assert Run.objects.finish(run, RunStatus.FAILED, error_message="boom") is True

        assert (run.status, run.error_message) == (RunStatus.FAILED, "boom")
        run.refresh_from_db()
        assert (run.status, run.error_message) == (RunStatus.FAILED, "boom")
        badge.assert_called_once()
        assert run_finished_spy.call_args.kwargs["run"] is run
        assert run_finished_spy.call_args.kwargs["skip_dispatch"] is False
        assert run_finished_spy.call_args.kwargs["never_started"] is False

    def test_finish_dead_leaves_the_task_running_when_the_run_finish_is_refused(self, run_finished_spy, badge):
        run = _create_run(status=RunStatus.RUNNING)
        hold_slot(run, silent_for=timedelta(minutes=10))

        finished = Run.objects.finish_dead(
            run, where=Q(status=RunStatus.READY), error=DeadWorkerError, message="dead", now=timezone.now()
        )

        assert finished is False
        assert DBTaskResult.objects.get(run=run).status == "RUNNING"

    def test_the_badge_refresh_waits_for_the_commit(self, badge):
        run = _create_run()

        with TestCase.captureOnCommitCallbacks(execute=False) as callbacks:
            Run.objects.finish(run, RunStatus.SUCCESSFUL)
        badge.assert_not_called()
        for callback in callbacks:
            callback()
        badge.assert_called_once()

    def test_it_forwards_the_emit_flags(self, run_finished_spy):
        run = _create_run()

        Run.objects.finish(run, RunStatus.FAILED, skip_dispatch=True, never_started=True)

        assert run_finished_spy.call_args.kwargs["skip_dispatch"] is True
        assert run_finished_spy.call_args.kwargs["never_started"] is True

    def test_a_chat_run_refreshes_the_badge_without_emitting(self, run_finished_spy, badge):
        run = _create_run(trigger_type=SessionOrigin.CHAT)

        with TestCase.captureOnCommitCallbacks(execute=True):
            assert Run.objects.finish(run, RunStatus.SUCCESSFUL) is True

        badge.assert_called_once()
        assert not run_finished_spy.called

    @pytest.mark.parametrize("trigger_type", [SessionOrigin.CHAT, SessionOrigin.API_JOB])
    def test_every_finished_run_emits_run_ended_chat_included(self, trigger_type):
        run = _create_run(trigger_type=trigger_type)
        spy = MagicMock()
        run_ended.connect(spy, dispatch_uid="tests-run-ended-spy")
        try:
            Run.objects.finish(run, RunStatus.SUCCESSFUL)
        finally:
            run_ended.disconnect(dispatch_uid="tests-run-ended-spy")

        assert spy.call_args.kwargs["run"] is run

    def test_a_finished_row_is_never_overwritten(self, run_finished_spy, badge):
        run = _create_run()
        Run.objects.filter(pk=run.pk).update(status=RunStatus.SUCCESSFUL)

        with TestCase.captureOnCommitCallbacks(execute=True):
            assert Run.objects.finish(run, RunStatus.FAILED, error_message="late") is False

        run.refresh_from_db()
        assert (run.status, run.error_message) == (RunStatus.SUCCESSFUL, "")
        badge.assert_not_called()
        assert not run_finished_spy.called

    def test_a_row_failing_the_guard_is_left_alone(self, run_finished_spy):
        run = _create_run(status=RunStatus.RUNNING)

        assert Run.objects.finish(run, RunStatus.FAILED, where=Q(status=RunStatus.READY)) is False

        assert run.status == RunStatus.RUNNING
        run.refresh_from_db()
        assert run.status == RunStatus.RUNNING
        assert not run_finished_spy.called

    def test_a_non_terminal_status_is_refused(self):
        run = _create_run(status=RunStatus.READY)

        with pytest.raises(ValueError, match="not a terminal run status"):
            Run.objects.finish(run, RunStatus.RUNNING)

    def test_a_failing_receiver_neither_stops_the_others_nor_the_finish(self):
        def _broken(sender, run, **kwargs):
            raise RuntimeError("receiver down")

        later = MagicMock()
        run_finished.connect(_broken, dispatch_uid="test-managers-broken")
        run_finished.connect(later, dispatch_uid="test-managers-later")
        try:
            run = _create_run()
            assert Run.objects.finish(run, RunStatus.SUCCESSFUL) is True
        finally:
            run_finished.disconnect(dispatch_uid="test-managers-broken")
            run_finished.disconnect(dispatch_uid="test-managers-later")

        later.assert_called_once()
        run.refresh_from_db()
        assert run.status == RunStatus.SUCCESSFUL


@pytest.mark.django_db
class TestCancel:
    @pytest.mark.parametrize("status", [RunStatus.READY, RunStatus.QUEUED])
    def test_a_run_that_is_not_running_finishes_failed_at_once(self, run_finished_spy, badge, status):
        run = _create_run(status=status)

        assert Run.objects.cancel(run) is True

        assert run.status == RunStatus.FAILED
        run.refresh_from_db()
        assert (run.status, run.error_message) == (RunStatus.FAILED, CANCELLED_BY_COORDINATOR_MESSAGE)
        assert run.started_at is not None and run.finished_at is not None
        assert run.is_cancelled
        assert run_finished_spy.call_args.kwargs["never_started"] is True

    def test_its_queued_task_fails_with_it_so_no_worker_claims_it(self, run_finished_spy, badge):
        run = _create_run(status=RunStatus.READY)
        Run.objects.filter(pk=run.pk).update(task_result=make_task_result(status="READY"))

        assert Run.objects.cancel(run) is True

        task_result = DBTaskResult.objects.get(run=run)
        assert task_result.status == "FAILED"
        assert task_result.exception_class_path == "sessions.executor.lock.RunStoppedError"

    def test_a_task_a_worker_claimed_is_left_to_it(self, run_finished_spy, badge):
        run = _create_run(status=RunStatus.READY)
        Run.objects.filter(pk=run.pk).update(task_result=make_task_result(status="RUNNING"))

        assert Run.objects.cancel(run) is True

        assert DBTaskResult.objects.get(run=run).status == "RUNNING"
        run.refresh_from_db()
        assert run.is_cancelled

    def test_a_running_run_is_only_asked_to_stop(self, run_finished_spy, badge):
        run = _create_run(status=RunStatus.RUNNING)

        assert Run.objects.cancel(run) is True

        assert run.status == RunStatus.RUNNING
        run.refresh_from_db()
        assert (run.status, run.error_message) == (RunStatus.RUNNING, "")
        assert run.cancel_requested_at is not None
        assert not run.is_cancelled
        assert not run_finished_spy.called

    def test_a_running_run_keeps_what_its_task_recorded(self, run_finished_spy, badge):
        task_result = make_task_result(
            status="SUCCESSFUL",
            return_value={
                "response": "Opened the merge request.",
                "code_changes": True,
                "merge_request_id": 7,
                "merge_request_web_url": "https://git.example/mr/7",
            },
        )
        run = _create_run(status=RunStatus.RUNNING)
        Run.objects.filter(pk=run.pk).update(task_result=task_result)
        Run.objects.cancel(run)

        run = Run.objects.select_related("task_result").get(pk=run.pk)
        assert run.sync_and_save() is True

        run.refresh_from_db()
        assert (run.status, run.merge_request_web_url) == (RunStatus.SUCCESSFUL, "https://git.example/mr/7")
        assert not run.is_cancelled

    def test_a_running_run_its_task_stops_is_cancelled(self, run_finished_spy, badge):
        run = _create_run(status=RunStatus.RUNNING)
        Run.objects.filter(pk=run.pk).update(
            task_result=make_task_result(status="FAILED", exception_class_path="sessions.executor.run.RunStoppedError")
        )
        Run.objects.cancel(run)

        run = Run.objects.select_related("task_result").get(pk=run.pk)
        run.sync_and_save()

        run.refresh_from_db()
        assert run.is_cancelled
        assert run_finished_spy.call_args.kwargs["never_started"] is False

    def test_a_run_asked_once_is_not_asked_again(self, run_finished_spy, badge):
        run = _create_run(status=RunStatus.RUNNING)
        Run.objects.cancel(run)

        assert Run.objects.cancel(run) is False

    def test_a_running_run_whose_worker_stopped_heartbeating_finishes_failed_at_once(self, run_finished_spy, badge):
        run = _create_run(status=RunStatus.RUNNING)
        hold_slot(run, silent_for=timedelta(minutes=10))

        assert Run.objects.cancel(run) is True

        run.refresh_from_db()
        assert (run.status, run.error_message) == (RunStatus.FAILED, CANCELLED_BY_COORDINATOR_MESSAGE)
        assert run.is_cancelled and run.finished_at is not None
        assert run_finished_spy.call_args.kwargs["never_started"] is False
        task_result = DBTaskResult.objects.get(run=run)
        assert task_result.status == "FAILED"
        assert task_result.exception_class_path == "sessions.executor.lock.RunStoppedError"

    def test_a_repeated_cancel_finishes_a_run_whose_worker_stopped_heartbeating_since(self, run_finished_spy, badge):
        run = _create_run(status=RunStatus.RUNNING)
        hold_slot(run, silent_for=timedelta(seconds=30))
        assert Run.objects.cancel(run) is True
        assert not run_finished_spy.called

        Session.objects.filter(pk=run.session_id).update(last_active_at=timezone.now() - timedelta(minutes=10))

        assert Run.objects.cancel(run) is True
        run.refresh_from_db()
        assert run.is_cancelled

    @pytest.mark.parametrize(
        ("holder", "silent_for"),
        [
            pytest.param(None, timedelta(seconds=30), id="heartbeating"),
            pytest.param("job-other", timedelta(minutes=10), id="waiting-behind-another-holder"),
        ],
    )
    def test_a_running_run_not_known_dead_is_only_asked_to_stop(self, run_finished_spy, badge, holder, silent_for):
        run = _create_run(status=RunStatus.RUNNING)
        hold_slot(run, silent_for=silent_for, holder=holder)

        assert Run.objects.cancel(run) is True

        run.refresh_from_db()
        assert run.status == RunStatus.RUNNING
        assert not run_finished_spy.called

    def test_a_silent_run_whose_worker_is_still_alive_is_only_asked_to_stop(self, run_finished_spy, badge):
        run = _create_run(status=RunStatus.RUNNING)
        worker_liveness.refresh(hold_slot(run, silent_for=timedelta(minutes=10)))

        assert Run.objects.cancel(run) is True

        run.refresh_from_db()
        assert run.status == RunStatus.RUNNING
        assert not run_finished_spy.called

    def test_a_finished_run_is_left_as_it_ended(self, run_finished_spy, badge):
        run = _create_run(status=RunStatus.SUCCESSFUL)

        assert Run.objects.cancel(run) is False

        run.refresh_from_db()
        assert (run.status, run.cancel_requested_at) == (RunStatus.SUCCESSFUL, None)
        assert not run_finished_spy.called


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("requested", [True, False])
async def test_acancel_requested_is_true_once_cancel_asked(requested):
    run = await sync_to_async(_create_run)(status=RunStatus.RUNNING)
    if requested:
        await sync_to_async(Run.objects.cancel)(run)

    assert await Run.objects.acancel_requested(str(run.pk)) is requested


@pytest.mark.django_db
class TestUpdateUnfinished:
    def test_a_finished_row_is_left_alone(self, badge):
        run = _create_run(status=RunStatus.SUCCESSFUL)

        assert Run.objects.update_unfinished(run, status=RunStatus.RUNNING) is False

        run.refresh_from_db()
        assert run.status == RunStatus.SUCCESSFUL
        badge.assert_not_called()

    def test_a_terminal_status_is_refused(self):
        run = _create_run(status=RunStatus.RUNNING)

        with pytest.raises(ValueError, match="is a terminal run status"):
            Run.objects.update_unfinished(run, status=RunStatus.FAILED)


@pytest.mark.django_db(transaction=True)
class TestAfinish:
    async def test_it_writes_refreshes_the_badge_and_emits(self, run_finished_spy):
        run = await sync_to_async(_create_run)()

        with patch("core.ui_events.publisher.runs_changed") as publish:
            assert await Run.objects.afinish(run, RunStatus.WAITING_INPUT, question={"q": 1}) is True

        await run.arefresh_from_db()
        assert (run.status, run.question) == (RunStatus.WAITING_INPUT, {"q": 1})
        publish.assert_called_once()
        assert run_finished_spy.call_args.kwargs["run"] is run

    async def test_a_chat_run_refreshes_the_badge_without_emitting(self, run_finished_spy):
        run = await sync_to_async(_create_run)(trigger_type=SessionOrigin.CHAT)

        with patch("core.ui_events.publisher.runs_changed") as publish:
            assert await Run.objects.afinish(run, RunStatus.FAILED) is True

        publish.assert_called_once()
        assert not run_finished_spy.called

    async def test_the_worker_threads_connection_is_returned_even_when_a_receiver_raises(self):
        run = await sync_to_async(_create_run)(trigger_type=SessionOrigin.CHAT)

        with (
            patch("core.ui_events.publisher.runs_changed"),
            patch("sessions.managers.close_old_connections") as close,
            patch.object(type(Run.objects), "_emit_run_finished", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError),
        ):
            await Run.objects.afinish(run, RunStatus.SUCCESSFUL)

        close.assert_called_once_with()

    async def test_a_finished_row_is_never_overwritten(self, run_finished_spy):
        run = await sync_to_async(_create_run)()
        await Run.objects.filter(pk=run.pk).aupdate(status=RunStatus.FAILED)

        with patch("core.ui_events.publisher.runs_changed") as publish:
            assert await Run.objects.afinish(run, RunStatus.SUCCESSFUL) is False

        publish.assert_not_called()
        assert not run_finished_spy.called


@pytest.mark.django_db
class TestMultiRepoVisibility:
    @staticmethod
    def _user(django_user_model, name):
        return django_user_model.objects.create_user(username=name, email=f"{name}@x.io", password="x")  # noqa: S106

    @staticmethod
    def _session(extra=(), **kwargs):
        session = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.API_JOB, repo_id="g/app", **kwargs
        )
        for position, repo_id in enumerate(extra, start=1):
            SessionRepository.objects.create(session=session, position=position, repo_id=repo_id)
        run = Run.objects.create(session=session, trigger_type=SessionOrigin.API_JOB, repo_id="g/app")
        return session, run

    def test_hidden_from_user_reading_only_the_main_repository(self, django_user_model):
        user = self._user(django_user_model, "main-only")
        session, run = self._session(extra=["g/mod"])
        grant_read_access(user, "g/app")

        assert not Session.objects.visible_to(user).filter(pk=session.pk).exists()
        assert not Run.objects.visible_to(user).filter(pk=run.pk).exists()

    def test_visible_to_user_reading_every_repository(self, django_user_model):
        user = self._user(django_user_model, "all-repos")
        session, run = self._session(extra=["g/mod", "g/lib"])
        for repo_id in ("g/app", "g/mod", "g/lib"):
            grant_read_access(user, repo_id)

        assert Session.objects.visible_to(user).filter(pk=session.pk).exists()
        assert Run.objects.visible_to(user).filter(pk=run.pk).exists()

    def test_visible_to_owner_and_admin_without_repository_access(self, django_user_model, admin_user):
        owner = self._user(django_user_model, "owner")
        session, run = self._session(extra=["g/mod"], user=owner)
        run.user = owner
        run.save()

        for user in (owner, admin_user):
            assert Session.objects.visible_to(user).filter(pk=session.pk).exists()
            assert Run.objects.visible_to(user).filter(pk=run.pk).exists()

    def test_single_repository_session_still_visible_with_main_access(self, django_user_model):
        user = self._user(django_user_model, "single")
        session, run = self._session()
        grant_read_access(user, "g/app")

        assert Session.objects.visible_to(user).filter(pk=session.pk).exists()
        assert Run.objects.visible_to(user).filter(pk=run.pk).exists()


@pytest.mark.django_db
class TestSubmoduleRows:
    @staticmethod
    def _session(**kwargs) -> tuple[Session, Run]:
        session = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.API_JOB, repo_id="g/app", **kwargs
        )
        SessionRepository.objects.create(session=session, position=1, repo_id="g/mod")
        SessionSubmodule.objects.create(
            session=session, root_repo_id="g/app", parent_repo_id="g/app", path="libs/core", repo_id="g/core"
        )
        return session, Run.objects.create(session=session, trigger_type=SessionOrigin.API_JOB, repo_id="g/app")

    def test_hidden_from_a_reader_of_every_repository_but_a_submodules(self, other_user):
        session, run = self._session()
        for repo_id in ("g/app", "g/mod"):
            grant_read_access(other_user, repo_id)

        assert not Session.objects.visible_to(other_user).filter(pk=session.pk).exists()
        assert not Run.objects.visible_to(other_user).filter(pk=run.pk).exists()

    def test_visible_to_a_reader_of_every_repository_and_submodule(self, other_user):
        session, run = self._session()
        for repo_id in ("g/app", "g/mod", "g/core"):
            grant_read_access(other_user, repo_id)

        assert Session.objects.visible_to(other_user).filter(pk=session.pk).exists()
        assert Run.objects.visible_to(other_user).filter(pk=run.pk).exists()

    def test_an_admin_sees_it_without_access(self, admin_user):
        session, run = self._session()

        assert Session.objects.visible_to(admin_user).filter(pk=session.pk).exists()
        assert Run.objects.visible_to(admin_user).filter(pk=run.pk).exists()

    def test_hidden_from_its_owner_and_run_starter_who_cant_read_a_submodule(self, member_user):
        session, run = self._session(user=member_user)
        Run.objects.filter(pk=run.pk).update(user=member_user)

        assert not Session.objects.visible_to(member_user).filter(pk=session.pk).exists()
        assert not Run.objects.visible_to(member_user).filter(pk=run.pk).exists()

    def test_visible_to_its_owner_who_reads_every_submodule(self, member_user):
        session, _run = self._session(user=member_user)
        grant_read_access(member_user, "g/core")

        assert Session.objects.visible_to(member_user).filter(pk=session.pk).exists()

    def test_a_submodule_merge_pending_is_live_work(self):
        session, _run = self._session()
        Run.objects.filter(session=session).update(status=RunStatus.SUCCESSFUL)
        idle = Session.objects.filter(pk=session.pk).without_live_work()

        assert idle.exists()
        SessionSubmodule.objects.filter(session=session).update(merge_pending=True)
        assert not idle.exists()

    def test_a_submodules_merge_request_finds_its_session(self):
        session, _run = self._session()
        SessionSubmodule.objects.filter(session=session).update(merge_request_iid=12)

        assert list(Session.objects.on_merge_request(12, repo_id="g/core")) == [session]
        assert not Session.objects.on_merge_request(12, repo_id="g/app").exists()


@pytest.mark.django_db
class TestOwnedBy:
    def test_an_admin_gets_only_their_own_sessions(self, admin_user, other_user):
        mine = Session.objects.create(thread_id=str(uuid.uuid4()), origin=SessionOrigin.CHAT, user=admin_user)
        Session.objects.create(thread_id=str(uuid.uuid4()), origin=SessionOrigin.CHAT, user=other_user)

        assert list(Session.objects.owned_by(admin_user)) == [mine]

    def test_a_run_actor_owns_the_shared_thread(self, other_user):
        SocialAccount.objects.create(user=other_user, provider="gitlab", uid="77")
        session = Session.objects.create(thread_id=str(uuid.uuid4()), origin=SessionOrigin.ISSUE_WEBHOOK)
        Run.objects.create(
            session=session,
            trigger_type=SessionOrigin.ISSUE_WEBHOOK,
            repo_id="acme/api",
            external_provider="gitlab",
            external_uid="77",
        )

        assert list(Session.objects.owned_by(other_user)) == [session]


def _run_at(session, created_at, **fields) -> Run:
    run = Run.objects.create(
        session=session, trigger_type=session.origin, repo_id=session.repo_id, user=session.user, **fields
    )
    Run.objects.filter(pk=run.pk).update(created_at=created_at)
    return run


def _session(user, origin=SessionOrigin.UI_JOB, **fields) -> Session:
    return Session.objects.create(thread_id=str(uuid.uuid4()), origin=origin, repo_id="acme/api", user=user, **fields)


@pytest.mark.django_db
class TestRecentAgentModels:
    def test_newest_first_each_once_and_only_the_persons_own(self, member_user, other_user):
        for user, model in [
            (member_user, "openrouter:old"),
            (member_user, "openrouter:kimi"),
            (member_user, ""),
            (other_user, "openrouter:theirs"),
            (member_user, "openrouter:old"),
        ]:
            _session(user, agent_model=model)

        assert Session.objects.recent_agent_models(member_user) == ["openrouter:old", "openrouter:kimi"]

    def test_reads_only_the_newest_sessions(self, member_user):
        for model in ("openrouter:old", "openrouter:new"):
            _session(member_user, agent_model=model)

        with patch("sessions.managers.RECENT_MODELS_SESSIONS", 1):
            assert Session.objects.recent_agent_models(member_user) == ["openrouter:new"]


@pytest.mark.django_db
class TestStartedBy:
    def test_matches_the_user_or_their_linked_account_never_the_platform_username(self, member_user, other_user):
        SocialAccount.objects.create(user=member_user, provider="gitlab", uid="77")
        by_user = _run_at(_session(member_user), timezone.now())
        by_linked_account = _run_at(_session(None), timezone.now(), external_provider="gitlab", external_uid="77")
        _run_at(_session(None), timezone.now(), external_provider="github", external_uid="77")
        _run_at(_session(None), timezone.now(), external_username=member_user.username)
        _run_at(_session(other_user), timezone.now())

        assert set(Run.objects.started_by(member_user)) == {by_user, by_linked_account}


@pytest.mark.django_db
class TestLatestInSession:
    def test_keeps_only_the_newest_run_of_each_session(self, member_user):
        now = timezone.now()
        session = _session(member_user)
        _run_at(session, now - timedelta(hours=1))
        newest = _run_at(session, now)
        other = _run_at(_session(member_user), now - timedelta(days=1))

        assert set(Run.objects.latest_in_session()) == {newest, other}

    def test_a_tie_on_created_at_goes_to_the_higher_id(self, member_user):
        now = timezone.now()
        session = _session(member_user)
        runs = sorted([_run_at(session, now), _run_at(session, now)], key=lambda run: run.id)

        assert list(Run.objects.latest_in_session()) == [runs[-1]]


@pytest.mark.django_db
class TestWithSessionStatus:
    def _status(self, session) -> str | None:
        return Session.objects.with_session_status().get(pk=session.pk).session_status

    @pytest.mark.parametrize("status", sorted(RunStatus))
    def test_is_the_latest_runs_status(self, member_user, status):
        session = _session(member_user)
        _run_at(session, timezone.now() - timedelta(minutes=5), status=RunStatus.FAILED)
        _run_at(session, timezone.now(), status=status)

        assert self._status(session) == status

    @pytest.mark.parametrize(
        ("fields", "status"),
        [
            ({"error_message": "boom"}, SessionStatus.FAILED),
            ({"cancel_requested_at": timezone.now()}, SessionStatus.STOPPED),
            *[({"error_message": label}, SessionStatus.STOPPED) for label in sorted(NOT_RUN_LABELS)],
            ({"error_message": NOT_STARTED_MERGED}, SessionStatus.STOPPED),
            ({"error_message": NOT_STARTED_CLOSED}, SessionStatus.STOPPED),
            ({"error_message": NOT_STARTED_ACCESS_DENIED}, SessionStatus.FAILED),
            ({"error_message": NOT_STARTED_BRANCH_GONE}, SessionStatus.FAILED),
        ],
    )
    def test_is_stopped_for_a_run_that_did_not_fail_on_its_own(self, member_user, fields, status):
        session = _session(member_user)
        _run_at(session, timezone.now(), status=RunStatus.FAILED, **fields)

        assert self._status(session) == status

    def test_a_run_asked_to_stop_keeps_its_status_until_it_ends(self, member_user):
        session = _session(member_user)
        _run_at(session, timezone.now(), status=RunStatus.RUNNING, cancel_requested_at=timezone.now())

        assert self._status(session) == SessionStatus.RUNNING

    def test_a_session_without_runs_has_none(self, member_user):
        assert self._status(_session(member_user)) is None


@pytest.mark.django_db
class TestWithRowRuns:
    def test_loads_only_the_newest_run_of_each_session(self, member_user, django_assert_num_queries):
        now = timezone.now()
        session = _session(member_user)
        for hours in (3, 2, 1):
            _run_at(session, now - timedelta(hours=hours))
        newest = _run_at(session, now)
        other_newest = _run_at(_session(member_user), now - timedelta(days=1))

        with django_assert_num_queries(2):
            rows = {row.pk: row.latest_runs for row in Session.objects.with_row_runs()}

        assert rows == {session.pk: [newest], other_newest.session_id: [other_newest]}

    def test_a_session_without_runs_has_none(self, member_user):
        session = _session(member_user)

        assert Session.objects.with_row_runs().get(pk=session.pk).latest_runs == []


def _mr_run(session, created_at, iid=None, url="") -> Run:
    return _run_at(session, created_at, merge_request_iid=iid, merge_request_web_url=url)


@pytest.mark.django_db
class TestWithLinkedMergeRequest:
    @pytest.mark.parametrize(
        ("scoped_iid", "runs", "expected"),
        [
            (None, [(None, ""), (12, "https://git/mr/12"), (9, "https://git/mr/9")], (12, "https://git/mr/12")),
            (5, [(12, "https://git/mr/12"), (5, "https://git/mr/5")], (5, "https://git/mr/5")),
            (5, [(5, ""), (5, "https://git/mr/5")], (5, "https://git/mr/5")),
            (5, [(12, "https://git/mr/12")], (5, None)),
            (5, [(None, "")], (5, None)),
            (None, [(None, "")], (None, None)),
        ],
        ids=[
            "newest-run-that-published",
            "session-scope-wins",
            "older-run-url",
            "never-another-mrs-url",
            "no-url",
            "none",
        ],
    )
    def test_annotates_the_iid_and_url_a_row_links(self, member_user, scoped_iid, runs, expected):
        now = timezone.now()
        session = _session(member_user, merge_request_iid=scoped_iid)
        for age, (iid, url) in enumerate(runs):
            _mr_run(session, now - timedelta(minutes=age), iid, url)

        row = Session.objects.with_linked_merge_request().get(pk=session.pk)

        assert (row.linked_mr_iid, row.linked_mr_url) == expected

    def test_adds_no_query(self, member_user, django_assert_num_queries):
        _mr_run(_session(member_user), timezone.now(), 7, "https://git/mr/7")

        with django_assert_num_queries(1):
            [row] = Session.objects.with_linked_merge_request()

        assert (row.linked_mr_iid, row.linked_mr_url) == (7, "https://git/mr/7")


@pytest.mark.django_db
class TestWithRetried:
    def _retried(self, run, user) -> bool:
        return Run.objects.with_retried(user).get(pk=run.pk).retried

    def test_a_later_run_with_the_same_prompt_and_repository_retries_it(self, member_user):
        now = timezone.now()
        failed = _run_at(_session(member_user), now - timedelta(hours=1), prompt="Fix it")
        _run_at(_session(member_user), now, prompt="Fix it")

        assert self._retried(failed, member_user) is True

    def test_a_different_prompt_or_an_empty_one_does_not(self, member_user):
        now = timezone.now()
        failed = _run_at(_session(member_user), now - timedelta(hours=1), prompt="Fix it")
        _run_at(_session(member_user), now, prompt="Something else")
        empty = _run_at(_session(member_user), now - timedelta(hours=1))
        _run_at(_session(member_user), now)

        assert (self._retried(failed, member_user), self._retried(empty, member_user)) == (False, False)

    def test_a_later_run_of_the_same_schedule_retries_it(self, member_user):
        schedule = ScheduledJob.objects.create(
            user=member_user, name="s", prompt="p", repos=[{"repo_id": "acme/api", "ref": ""}]
        )
        now = timezone.now()
        failed = _run_at(_session(member_user, SessionOrigin.SCHEDULE, scheduled_job=schedule), now - timedelta(1))
        _run_at(_session(member_user, SessionOrigin.SCHEDULE, scheduled_job=schedule), now)

        assert self._retried(failed, member_user) is True

    def test_the_service_account_running_its_prompt_again_retries_it_for_every_reader(
        self, admin_user, service_account
    ):
        now = timezone.now()
        failed = _run_at(_session(service_account), now - timedelta(hours=1), prompt="Fix it")
        _run_at(_session(service_account), now, prompt="Fix it")

        assert self._retried(failed, admin_user) is True

    def test_someone_else_running_a_persons_prompt_does_not_retry_it(self, member_user, admin_user):
        now = timezone.now()
        failed = _run_at(_session(member_user), now - timedelta(hours=1), prompt="Fix it")
        _run_at(_session(admin_user), now, prompt="Fix it")

        assert self._retried(failed, member_user) is False


@pytest.mark.django_db
class TestEndedBySessionOwner:
    def test_lists_the_owners_ended_runs_newest_first(self, admin_user, service_account):
        now = timezone.now()
        session = _session(service_account)
        older = _run_at(session, now - timedelta(hours=2), status=RunStatus.FAILED)
        newest = _run_at(session, now - timedelta(hours=1), status=RunStatus.WAITING_INPUT)
        _run_at(session, now, status=RunStatus.RUNNING)
        answered = _run_at(session, now, status=RunStatus.SUCCESSFUL)
        Run.objects.filter(pk=answered.pk).update(user=admin_user)

        assert list(Run.objects.ended_by_session_owner(session.pk, service_account.pk)) == [newest, older]


@pytest.mark.django_db
class TestArchived:
    def _session(self, user):
        return Session.objects.create(thread_id=str(uuid.uuid4()), origin=SessionOrigin.CHAT, user=user)

    def test_the_list_leaves_out_archived_sessions_unless_asked_for_them(self, member_user):
        shown = self._session(member_user)
        archived = self._session(member_user)
        Session.objects.filter(pk=archived.pk).update(archived_at=timezone.now())

        assert list(Session.objects.listed_for(member_user, mine=True)) == [shown]
        assert list(Session.objects.listed_for(member_user, mine=True, archived=True)) == [archived]
        assert set(Session.objects.listed_for(member_user, mine=True, archived=None)) == {shown, archived}


def _secret_session(user, **fields) -> Session:
    return Session.objects.create(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.SCHEDULE, repo_id="acme/secret", user=user, **fields
    )


def _spend(**fields) -> SpendRecord:
    fields.setdefault("trigger_type", SessionOrigin.CHAT)
    return SpendRecord.objects.create(occurred_at=timezone.now(), model="m", **fields)


@pytest.mark.django_db
class TestSpendRecordVisibility:
    def test_a_member_sees_their_own_readable_and_subscribed_records(self, member_user, other_user):
        grant_read_access(member_user, "acme/api")
        schedule = ScheduledJob.objects.create(
            user=other_user, name="s", prompt="p", repos=[{"repo_id": "acme/secret", "ref": ""}]
        )
        schedule.subscribers.add(member_user)
        own = _spend(user=member_user, repo_id="acme/secret")
        readable = _spend(user=other_user, repo_id="acme/api", session=_session(other_user))
        subscribed = _spend(
            user=other_user, repo_id="acme/secret", session=_secret_session(other_user, scheduled_job=schedule)
        )
        _spend(user=other_user, repo_id="acme/secret", session=_secret_session(other_user))

        assert set(SpendRecord.objects.visible_to(member_user)) == {own, readable, subscribed}

    def test_a_session_with_an_unreadable_extra_repository_hides_its_records(self, member_user, other_user):
        grant_read_access(member_user, "acme/api")
        session = _session(other_user)
        SessionRepository.objects.create(session=session, position=1, repo_id="acme/secret")
        _spend(user=other_user, repo_id="acme/api", session=session)

        assert not SpendRecord.objects.visible_to(member_user).exists()

    def test_a_record_with_no_session_passes_on_its_repository_or_its_person(self, member_user, other_user, admin_user):
        grant_read_access(member_user, "acme/api")
        consolidation = _spend(task=SpendTask.MEMORY_CONSOLIDATION, trigger_type="", repo_id="acme/api")
        batch_title = _spend(task=SpendTask.TITLE, trigger_type="", user=other_user)

        assert set(SpendRecord.objects.visible_to(member_user)) == {consolidation}
        assert set(SpendRecord.objects.visible_to(other_user)) == {batch_title}
        assert set(SpendRecord.objects.visible_to(admin_user)) == {consolidation, batch_title}

    def test_started_by_and_the_kind_filters(self, member_user, other_user):
        SocialAccount.objects.create(user=member_user, provider="gitlab", uid="77")
        mine = _spend(user=member_user)
        linked = _spend(task=SpendTask.TITLE, trigger_type="", external_provider="gitlab", external_uid="77")
        _spend(user=other_user)

        assert set(SpendRecord.objects.started_by(member_user)) == {mine, linked}
        assert list(SpendRecord.objects.started_by(member_user).run_spend()) == [mine]


@pytest.mark.django_db
class TestServiceAccountVisibility:
    @pytest.fixture(autouse=True)
    def _listed_web_shop(self, service_account):
        RepositoryCatalog.objects.create(
            provider="gitlab",
            slug="acme/web-shop",
            name="web-shop",
            default_branch="main",
            html_url="https://example/acme/web-shop",
            synced_at=timezone.now(),
        )
        ServiceAccountRepository.objects.create(
            service_account=service_account, provider="gitlab", repo_id="acme/web-shop"
        )

    @staticmethod
    def _session(user) -> tuple[Session, Run]:
        session = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.API_JOB, repo_id="acme/web-shop", user=user
        )
        run = Run.objects.create(
            session=session, trigger_type=SessionOrigin.API_JOB, repo_id="acme/web-shop", user=user
        )
        return session, run

    def test_it_sees_only_its_own_sessions_runs_and_spend_never_a_persons_on_a_listed_repository(
        self, service_account, member_user
    ):
        own, own_run = self._session(service_account)
        persons, persons_run = self._session(member_user)
        own_spend = _spend(user=service_account, repo_id="acme/web-shop", session=own, run=own_run)
        _spend(user=member_user, repo_id="acme/web-shop", session=persons, run=persons_run)
        _spend(task=SpendTask.MEMORY_CONSOLIDATION, trigger_type="", repo_id="acme/web-shop")

        assert list(Session.objects.visible_to(service_account)) == [own]
        assert list(Run.objects.visible_to(service_account)) == [own_run]
        assert list(SpendRecord.objects.visible_to(service_account)) == [own_spend]

    def test_its_session_that_fetched_an_unlisted_submodule_stays_visible(self, service_account):
        session, run = self._session(service_account)
        SessionSubmodule.objects.create(
            session=session, root_repo_id="acme/web-shop", parent_repo_id="acme/web-shop", path="lib", repo_id="acme/x"
        )

        assert list(Session.objects.visible_to(service_account)) == [session]
        assert list(Run.objects.visible_to(service_account)) == [run]

    def test_its_session_an_admin_continued_shows_whole_but_the_admins_run_is_not_its_own(
        self, service_account, admin_user
    ):
        session, own_run = self._session(service_account)
        admin_run = Run.objects.create(
            session=session, trigger_type=SessionOrigin.UI_JOB, repo_id="acme/web-shop", user=admin_user
        )
        artifacts = [
            RunArtifact.objects.create(run=run, title="t", filename="a.md", content_type="text/markdown", size=1)
            for run in (own_run, admin_run)
        ]
        _spend(user=admin_user, repo_id="acme/web-shop", session=session, run=admin_run)

        assert list(Session.objects.visible_to(service_account)) == [session]
        assert list(Run.objects.visible_to(service_account)) == [own_run]
        assert not SpendRecord.objects.visible_to(service_account).exists()
        assert set(RunArtifact.objects.visible_to(service_account)) == set(artifacts)
        assert set(Run.objects.visible_to(admin_user)) == {own_run, admin_run}

    @pytest.mark.parametrize("owner", ["member_user", None])
    def test_a_shared_thread_it_ran_in_stays_hidden_though_its_run_shows(self, request, service_account, owner):
        user = request.getfixturevalue(owner) if owner else None
        session = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.MR_WEBHOOK, repo_id="acme/web-shop", user=user
        )
        run = Run.objects.create(
            session=session, trigger_type=SessionOrigin.API_JOB, repo_id="acme/web-shop", user=service_account
        )
        RunArtifact.objects.create(run=run, title="t", filename="a.md", content_type="text/markdown", size=1)

        assert not Session.objects.visible_to(service_account).exists()
        assert not RunArtifact.objects.visible_to(service_account).exists()
        assert list(Run.objects.visible_to(service_account)) == [run]

    def test_a_platform_link_with_read_access_shows_it_nothing_more(self, service_account, member_user):
        grant_read_access(service_account, "acme/web-shop")
        persons, _run = self._session(member_user)

        assert not Session.objects.visible_to(service_account).filter(pk=persons.pk).exists()
        assert Session.objects.visible_to(member_user).filter(pk=persons.pk).exists()


def _person(username: str, role: str = Role.MEMBER) -> User:
    return User.objects.create_user(username=username, email=f"{username}@test.com", password="x", role=role)  # noqa: S106


def _owns(user: User, session: Session) -> tuple[bool, bool]:
    return (
        Session.objects.by_owner(user).filter(pk=session.pk).exists(),
        Session.objects.owned_by(user).filter(pk=session.pk).exists(),
    )


@pytest.mark.django_db
class TestServiceAccountOwnership:
    def test_it_owns_its_sessions_and_no_shared_thread_it_ran_in(self, service_account, member_user, platform):
        subscribe(service_account, "acme/web-shop")
        own, shared, persons = (
            Session.objects.create(
                thread_id=str(uuid.uuid4()), origin=SessionOrigin.MR_WEBHOOK, repo_id="acme/web-shop", user=owner
            )
            for owner in (service_account, None, member_user)
        )
        for session in (own, shared, persons):
            Run.objects.create(
                session=session, trigger_type=SessionOrigin.API_JOB, repo_id="acme/web-shop", user=service_account
            )

        assert [_owns(service_account, session) for session in (own, shared, persons)] == [
            (True, True),
            (False, False),
            (False, False),
        ]

    def test_a_person_still_owns_the_shared_thread_they_ran_in(self, member_user):
        shared = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.MR_WEBHOOK, repo_id="acme/web-shop"
        )
        Run.objects.create(
            session=shared, trigger_type=SessionOrigin.MR_WEBHOOK, repo_id="acme/web-shop", user=member_user
        )

        assert _owns(member_user, shared) == (True, True)


@pytest.mark.django_db
class TestSubscriberOwnership:
    @pytest.fixture
    def rt_session(self, service_account, platform) -> Session:
        subscribe(service_account, "acme/shared")
        subscribe(service_account, "acme/web-shop")
        return Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.MCP_JOB, repo_id="acme/web-shop", user=service_account
        )

    @pytest.mark.parametrize(("level", "owns"), [("write", True), ("read", False)])
    def test_a_subscriber_owns_it_while_they_write_its_repository(self, service_account, rt_session, level, owns):
        carla = _person("carla")
        grant_access(carla, "acme/web-shop", level)
        subscribe(service_account, "acme/web-shop", carla)

        assert _owns(carla, rt_session) == (owns, owns)
        assert Session.objects.visible_to(carla).filter(pk=rt_session.pk).exists()

    def test_writing_it_without_a_subscription_on_the_connected_platform_owns_nothing(
        self, service_account, rt_session, platform
    ):
        rui = _person("rui")
        grant_access(rui, "acme/web-shop")
        other = GitPlatform.GITHUB.value if platform == GitPlatform.GITLAB.value else GitPlatform.GITLAB.value
        row = ServiceAccountRepository.objects.create(
            service_account=service_account, provider=other, repo_id="acme/web-shop"
        )
        row.subscribers.add(rui)

        assert _owns(rui, rt_session) == (False, False)

    def test_a_subscription_to_an_extra_repository_only_owns_nothing(self, service_account, rt_session):
        SessionRepository.objects.create(session=rt_session, position=1, repo_id="acme/shared")
        dora = _person("dora")
        grant_access(dora, "acme/web-shop")
        grant_access(dora, "acme/shared")
        subscribe(service_account, "acme/shared", dora)

        assert _owns(dora, rt_session) == (False, False)

    @pytest.mark.parametrize(("level", "owns"), [("write", True), ("read", False)])
    def test_it_takes_write_on_every_repository_of_the_session(self, service_account, rt_session, level, owns):
        SessionRepository.objects.create(session=rt_session, position=1, repo_id="acme/shared")
        carla = _person("carla")
        grant_access(carla, "acme/web-shop")
        grant_access(carla, "acme/shared", level)
        subscribe(service_account, "acme/web-shop", carla)

        assert _owns(carla, rt_session) == (owns, owns)

    @pytest.mark.parametrize(("level", "owns"), [("read", True), (None, False)])
    def test_it_takes_read_on_every_submodule_the_session_fetched(self, service_account, rt_session, level, owns):
        SessionSubmodule.objects.create(
            session=rt_session,
            root_repo_id="acme/web-shop",
            parent_repo_id="acme/web-shop",
            path="lib",
            repo_id="acme/lib",
        )
        carla = _person("carla")
        grant_access(carla, "acme/web-shop")
        if level:
            grant_access(carla, "acme/lib", level)
        subscribe(service_account, "acme/web-shop", carla)

        assert _owns(carla, rt_session) == (owns, owns)

    @pytest.mark.parametrize("subscribed", [True, False])
    def test_an_admin_holds_it_in_mine_only_by_subscribing(self, service_account, rt_session, admin_user, subscribed):
        if subscribed:
            subscribe(service_account, "acme/web-shop", admin_user)

        assert _owns(admin_user, rt_session) == (True, subscribed)

    def test_a_person_s_session_on_the_repository_is_not_a_subscriber_s(self, service_account, rt_session):
        carla, dora = _person("carla"), _person("dora")
        grant_access(carla, "acme/web-shop")
        subscribe(service_account, "acme/web-shop", carla)
        doras = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.CHAT, repo_id="acme/web-shop", user=dora
        )

        assert _owns(carla, doras) == (False, False)

    def test_without_subscriptions_leaves_out_service_account_sessions(self, service_account, rt_session):
        carla = _person("carla")
        grant_access(carla, "acme/web-shop")
        subscribe(service_account, "acme/web-shop", carla)
        own = _session(carla)

        assert set(Session.objects.owned_by(carla)) == {own, rt_session}
        assert set(Session.objects.owned_by(carla, subscribes=False)) == {own}
        assert set(Session.objects.listed_for(carla, mine=True)) == {own, rt_session}
        assert set(Session.objects.listed_for(carla, mine=True, subscribes=False)) == {own}

    @pytest.mark.parametrize("who", ["member_user", "admin_user", "service_account"])
    def test_the_ownership_filters_build_with_no_query(self, request, django_assert_num_queries, who):
        user = request.getfixturevalue(who)

        with django_assert_num_queries(0):
            Session.objects.by_owner(user)
            Session.objects.owned_by(user)

    @pytest.mark.django_db(transaction=True)
    async def test_async_code_can_ask_whether_a_subscriber_owns_it(self, service_account, rt_session):
        carla = await sync_to_async(_person)("carla")
        await sync_to_async(grant_access)(carla, "acme/web-shop")
        await sync_to_async(subscribe)(service_account, "acme/web-shop", carla)

        assert await Session.objects.by_owner(carla).filter(pk=rt_session.pk).aexists()
