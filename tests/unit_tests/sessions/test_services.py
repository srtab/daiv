"""Tests for sessions.services — ported from activity/test_batch_submit.py and test_services.py."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async
from django_tasks_db.models import DBTaskResult, get_date_max
from sessions.inbox.drain import Drain
from sessions.models import ArchivedMerge, EventFailure, EventState, InboxEvent, Run, RunStatus, Session, SessionOrigin
from sessions.services import (
    BatchSubmitFailure,
    RepoTarget,
    TaskRun,
    acreate_run,
    aget_session_ref,
    aget_task_run,
    apersist_session_ref,
    areset_session_ref,
    asubmit_batch_runs,
    get_or_create_session,
    submit_batch_runs,
)
from sessions.validators import MAX_REPOS_PER_BATCH, validate_repo_list

from automation.agent.references import RefIn
from codebase.base import MergeRequest
from codebase.base import User as CodebaseUser
from tests.unit_tests.sessions.conftest import amake_merged_ownership

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _task_result_row(task_id: uuid.UUID) -> mock.Mock:
    DBTaskResult.objects.create(
        id=task_id,
        status="READY",
        task_path="sessions.executor.tasks.run_job_task",
        args_kwargs={"args": [], "kwargs": {}},
        queue_name="default",
        backend_name="default",
        run_after=get_date_max(),
        return_value={},
    )
    return mock.Mock(id=task_id)


async def _atask_result_row(task_id: uuid.UUID) -> mock.Mock:
    await DBTaskResult.objects.acreate(
        id=task_id,
        status="READY",
        task_path="sessions.executor.tasks.run_job_task",
        args_kwargs={"args": [], "kwargs": {}},
        queue_name="default",
        backend_name="default",
        run_after=get_date_max(),
        return_value={},
    )
    return mock.Mock(id=task_id)


async def _make_db_task_result() -> MagicMock:
    task_id = uuid.uuid4()
    await DBTaskResult.objects.acreate(
        id=task_id,
        status="READY",
        task_path="sessions.executor.tasks.run_job_task",
        args_kwargs={"args": [], "kwargs": {}},
        queue_name="default",
        backend_name="default",
        run_after=get_date_max(),
        return_value={},
    )
    return MagicMock(id=task_id)


def _patch_run_job_task(side_effect=None):
    mock_task = MagicMock()
    mock_task.aenqueue = AsyncMock(side_effect=side_effect)
    return patch("sessions.queue.run_job_task", mock_task), mock_task


# ---------------------------------------------------------------------------
# New-behavior tests (from the brief's Step 1)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_get_or_create_session_creates_with_origin():
    tid = str(uuid.uuid4())
    session = await sync_to_async(get_or_create_session)(
        thread_id=tid, origin=SessionOrigin.API_JOB, repo_id="g/r", ref="main"
    )
    assert session.thread_id == tid
    assert session.origin == SessionOrigin.API_JOB


@pytest.mark.django_db(transaction=True)
async def test_get_or_create_session_existing_keeps_origin_and_touches():
    tid = str(uuid.uuid4())
    first = await sync_to_async(get_or_create_session)(thread_id=tid, origin=SessionOrigin.ISSUE_WEBHOOK, repo_id="g/r")
    before = first.last_active_at
    again = await sync_to_async(get_or_create_session)(thread_id=tid, origin=SessionOrigin.API_JOB, repo_id="g/r")
    assert again.pk == first.pk
    assert again.origin == SessionOrigin.ISSUE_WEBHOOK  # first trigger wins
    await again.arefresh_from_db()
    assert again.last_active_at > before


@pytest.mark.django_db(transaction=True)
async def test_acreate_run_creates_session_and_run():
    tid = str(uuid.uuid4())
    run = await acreate_run(
        trigger_type=SessionOrigin.ISSUE_WEBHOOK,
        task_result_id=None,
        repo_id="g/r",
        thread_id=tid,
        external_username="gituser",
        prompt="fix the bug",
    )
    assert run.session_id == tid
    session = await Session.objects.aget(pk=tid)
    assert session.origin == SessionOrigin.ISSUE_WEBHOOK
    assert session.external_username == "gituser"


@pytest.mark.django_db(transaction=True)
async def test_submit_batch_creates_session_and_ready_run():
    task_id = uuid.uuid4()
    fake = await _atask_result_row(task_id)
    with patch("sessions.queue.run_job_task") as mock_task:
        mock_task.aenqueue = AsyncMock(return_value=fake)
        result = await asubmit_batch_runs(
            user=None, prompt="do it", repos=[RepoTarget(repo_id="g/r")], trigger_type=SessionOrigin.API_JOB
        )
    assert len(result.runs) == 1
    run = result.runs[0]
    assert run.status == RunStatus.READY
    assert await Session.objects.filter(pk=run.session_id).aexists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("given", [True, False], ids=["given", "minted"])
async def test_submit_batch_stamps_the_batch_id_the_caller_gives_or_a_fresh_one(given):
    batch_id = uuid.uuid4() if given else None
    with patch("sessions.queue.run_job_task") as mock_task:
        mock_task.aenqueue = AsyncMock(side_effect=[await _atask_result_row(uuid.uuid4()) for _ in range(2)])
        result = await asubmit_batch_runs(
            user=None,
            prompt="do it",
            repos=[RepoTarget(repo_id="g/r"), RepoTarget(repo_id="g/s")],
            trigger_type=SessionOrigin.API_JOB,
            batch_id=batch_id,
        )

    assert result.batch_id is not None
    if given:
        assert result.batch_id == batch_id
    assert {run.batch_id for run in result.runs} == {result.batch_id}


@pytest.mark.django_db(transaction=True)
async def test_submit_continuation_queues_when_thread_busy():
    tid = str(uuid.uuid4())
    task_id = uuid.uuid4()
    fake = await _atask_result_row(task_id)
    with patch("sessions.queue.run_job_task") as mock_task:
        mock_task.aenqueue = AsyncMock(return_value=fake)
        first = await asubmit_batch_runs(
            user=None, prompt="p1", repos=[RepoTarget(repo_id="g/r")], trigger_type=SessionOrigin.API_JOB, thread_id=tid
        )
        assert first.runs[0].status == RunStatus.READY
        second = await asubmit_batch_runs(
            user=None, prompt="p2", repos=[RepoTarget(repo_id="g/r")], trigger_type=SessionOrigin.API_JOB, thread_id=tid
        )
    assert second.runs[0].status == RunStatus.QUEUED
    assert await Run.objects.filter(session_id=tid).acount() == 2


# ---------------------------------------------------------------------------
# validate_repo_list tests (ported from activity)
# ---------------------------------------------------------------------------


class TestValidateRepoListNormalizes:
    def test_slashes_around_a_repo_id_are_dropped(self):
        assert validate_repo_list([{"repo_id": " /acme/api/ ", "ref": "main"}]) == [
            {"repo_id": "acme/api", "ref": "main"}
        ]

    def test_a_slashed_repo_id_duplicates_the_bare_one(self):
        with pytest.raises(ValueError, match="already in the list"):
            validate_repo_list([{"repo_id": "/acme/api", "ref": ""}, {"repo_id": "acme/api", "ref": ""}])

    def test_a_repo_id_of_only_slashes_is_refused(self):
        with pytest.raises(ValueError, match="non-empty"):
            validate_repo_list([{"repo_id": " / ", "ref": ""}])


class TestValidateRepoListDuplicates:
    def test_duplicate_with_ref_mentions_both_repo_and_ref(self):
        raw = [{"repo_id": "acme/api", "ref": "main"}, {"repo_id": "acme/api", "ref": "main"}]
        with pytest.raises(ValueError) as exc:
            validate_repo_list(raw)
        msg = str(exc.value)
        assert "acme/api" in msg
        assert "main" in msg

    def test_duplicate_without_ref_omits_on_clause(self):
        raw = [{"repo_id": "acme/api", "ref": ""}, {"repo_id": "acme/api", "ref": ""}]
        with pytest.raises(ValueError) as exc:
            validate_repo_list(raw)
        msg = str(exc.value)
        assert "acme/api" in msg
        assert " on " not in msg


# ---------------------------------------------------------------------------
# Sync batch submit tests (ported from TestSubmitBatchRunsSync)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestSubmitBatchRunsSync:
    def test_single_repo_creates_one_run_with_batch_id(self, member_user):
        task_id = uuid.uuid4()
        fake = _task_result_row(task_id)
        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = mock.AsyncMock(return_value=fake)
            result = submit_batch_runs(
                user=member_user,
                prompt="do it",
                repos=[RepoTarget(repo_id="a/b", ref="")],
                trigger_type=SessionOrigin.UI_JOB,
            )

        assert len(result.runs) == 1
        assert result.failed == []
        assert result.runs[0].batch_id == result.batch_id
        assert result.runs[0].repo_id == "a/b"
        assert result.runs[0].trigger_type == SessionOrigin.UI_JOB
        m_task.aenqueue.assert_awaited_once()
        enqueue_kwargs = m_task.aenqueue.await_args.kwargs
        assert enqueue_kwargs["repo_id"] == "a/b"
        assert enqueue_kwargs["prompt"] == "do it"
        assert enqueue_kwargs["ref"] is None
        assert enqueue_kwargs["agent_model"] is None
        assert enqueue_kwargs["agent_thinking_level"] is None
        assert "use_max" not in enqueue_kwargs
        assert enqueue_kwargs["thread_id"] == str(result.runs[0].session_id)

    def test_five_repos_creates_five_runs_sharing_batch_id(self, member_user):
        tasks_seen = []

        async def _aenqueue(**kwargs):
            tasks_seen.append(kwargs)
            return await _atask_result_row(uuid.uuid4())

        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = _aenqueue
            repos = [RepoTarget(repo_id=f"o/r{i}", ref="dev" if i % 2 else "") for i in range(5)]
            result = submit_batch_runs(user=member_user, prompt="p", repos=repos, trigger_type=SessionOrigin.UI_JOB)

        assert len(result.runs) == 5
        assert {r.batch_id for r in result.runs} == {result.batch_id}
        assert [t["repo_id"] for t in tasks_seen] == [f"o/r{i}" for i in range(5)]
        assert tasks_seen[0]["ref"] is None  # empty ref threads as None
        assert tasks_seen[1]["ref"] == "dev"
        # Each run gets a distinct session_id that matches the one passed to the task.
        run_session_ids = [str(r.session_id) for r in result.runs]
        assert all(run_session_ids)
        assert len(set(run_session_ids)) == 5
        task_thread_ids = [t["thread_id"] for t in tasks_seen]
        assert set(task_thread_ids) == set(run_session_ids)

    def test_oversized_repos_raises_value_error(self, member_user):
        repos = [RepoTarget(repo_id=f"o/r{i}", ref="") for i in range(MAX_REPOS_PER_BATCH + 1)]
        with pytest.raises(ValueError):
            submit_batch_runs(user=member_user, prompt="p", repos=repos, trigger_type=SessionOrigin.UI_JOB)

    @pytest.mark.usefixtures("runs_end_unannounced")
    def test_partial_enqueue_failure_is_best_effort(self, member_user):
        call_count = {"n": 0}

        async def _flaky(**kwargs):
            call_count["n"] += 1
            if call_count["n"] == 2:
                raise RuntimeError("DB hiccup")
            return await _atask_result_row(uuid.uuid4())

        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = _flaky
            repos = [
                RepoTarget(repo_id="o/a", ref=""),
                RepoTarget(repo_id="o/b", ref=""),
                RepoTarget(repo_id="o/c", ref=""),
            ]
            result = submit_batch_runs(user=member_user, prompt="p", repos=repos, trigger_type=SessionOrigin.UI_JOB)

        assert len(result.runs) == 2
        assert len(result.failed) == 1
        failure = result.failed[0]
        assert isinstance(failure, BatchSubmitFailure)
        assert failure.repo_id == "o/b"
        assert "DB hiccup" in failure.error

    def test_run_creation_failure_uses_run_creation_failed_prefix(self, member_user):
        """RunCreationFailed: prefix is used when acreate_run itself raises."""
        call_count = {"n": 0}

        async def _flaky_create(**kwargs):
            call_count["n"] += 1
            if call_count["n"] == 2:
                raise RuntimeError("constraint violation")
            # Delegate to real acreate_run for other calls.
            return await acreate_run(**kwargs)

        async def _aenqueue(**kwargs):
            return await _atask_result_row(uuid.uuid4())

        patch_create = mock.patch("sessions.services.acreate_run", side_effect=_flaky_create)
        patch_task, m_task = _patch_run_job_task()
        m_task.aenqueue = _aenqueue
        with patch_create, patch_task:
            repos = [RepoTarget(repo_id="o/a", ref=""), RepoTarget(repo_id="o/b", ref="")]
            result = submit_batch_runs(user=member_user, prompt="p", repos=repos, trigger_type=SessionOrigin.UI_JOB)

        assert len(result.runs) == 1
        assert len(result.failed) == 1
        failure = result.failed[0]
        assert failure.repo_id == "o/b"
        assert failure.error.startswith("RunCreationFailed:")
        assert "constraint violation" in failure.error

    def test_run_persists_scheduled_job_link(self, member_user):
        from schedules.models import Frequency, ScheduledJob

        schedule = ScheduledJob.objects.create(
            user=member_user,
            name="s",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.DAILY,
            time="12:00",
        )
        fake = _task_result_row(uuid.uuid4())
        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = mock.AsyncMock(return_value=fake)
            result = submit_batch_runs(
                user=member_user,
                prompt="p",
                repos=[RepoTarget(repo_id="x/y", ref="")],
                trigger_type=SessionOrigin.SCHEDULE,
                scheduled_job=schedule,
            )
        # The run's session should have the scheduled_job linked
        session = Session.objects.get(pk=result.runs[0].session_id)
        assert session.scheduled_job_id == schedule.pk


# ---------------------------------------------------------------------------
# Async batch submit tests (ported from TestAsubmitBatchRuns)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestAsubmitBatchRuns:
    async def test_async_variant_returns_same_shape(self, member_user):
        task_id = uuid.uuid4()

        async def _aenqueue(**kwargs):
            return await _atask_result_row(task_id)

        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = _aenqueue
            result = await asubmit_batch_runs(
                user=member_user,
                prompt="p",
                repos=[RepoTarget(repo_id="a/b", ref="")],
                trigger_type=SessionOrigin.API_JOB,
            )

        assert len(result.runs) == 1
        assert result.runs[0].batch_id == result.batch_id

    async def test_a_targets_own_prompt_replaces_the_batch_prompt_for_that_repository(self, member_user):
        patcher, mock_task = _patch_run_job_task(side_effect=[await _make_db_task_result() for _ in range(2)])
        with patcher:
            result = await asubmit_batch_runs(
                user=member_user,
                prompt="batch",
                repos=[RepoTarget(repo_id="a/b"), RepoTarget(repo_id="a/c", prompt="own")],
                trigger_type=SessionOrigin.API_JOB,
            )

        assert sorted((run.repo_id, run.prompt) for run in result.runs) == [("a/b", "batch"), ("a/c", "own")]
        assert sorted(call.kwargs["prompt"] for call in mock_task.aenqueue.call_args_list) == ["batch", "own"]

    async def test_every_row_of_the_batch_exists_before_any_task_is_queued(self, member_user):
        tasks = [await _make_db_task_result() for _ in range(3)]
        siblings_at_enqueue: list[int] = []

        async def enqueue(**kwargs):
            run = await Run.objects.aget(pk=kwargs["run_id"])
            siblings_at_enqueue.append(await Run.objects.filter(batch_id=run.batch_id).acount())
            return tasks[len(siblings_at_enqueue) - 1]

        patcher, _ = _patch_run_job_task(side_effect=enqueue)
        with patcher:
            result = await asubmit_batch_runs(
                user=member_user,
                prompt="p",
                repos=[RepoTarget(repo_id=f"a/r{i}") for i in range(3)],
                trigger_type=SessionOrigin.API_JOB,
            )

        assert len(result.runs) == 3
        assert siblings_at_enqueue == [3, 3, 3]

    @pytest.mark.usefixtures("runs_end_unannounced")
    async def test_the_outcomes_follow_the_targets_order(self, member_user):
        patcher, _ = _patch_run_job_task(side_effect=[RuntimeError("broker down"), await _make_db_task_result()])
        with patcher:
            result = await asubmit_batch_runs(
                user=member_user,
                prompt="p",
                repos=[RepoTarget(repo_id="a/b", prompt="first"), RepoTarget(repo_id="a/b", prompt="second")],
                trigger_type=SessionOrigin.API_JOB,
            )

        assert [type(outcome).__name__ for outcome in result.outcomes] == ["BatchSubmitFailure", "Run"]
        assert result.outcomes[1].prompt == "second"

    async def test_a_delegated_batch_opens_its_sessions_under_the_coordinators(self, member_user):
        coordinator = await Session.objects.acreate(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.API_JOB, repo_id="acme/coord"
        )
        patcher, mock_task = _patch_run_job_task()
        mock_task.aenqueue.return_value = await _make_db_task_result()
        with patcher:
            result = await asubmit_batch_runs(
                user=member_user,
                prompt="goal",
                repos=[RepoTarget(repo_id="a/b", prompt="do it")],
                trigger_type=SessionOrigin.DELEGATED_JOB,
                parent=coordinator,
            )

        assert await Session.objects.filter(pk=result.runs[0].session_id, parent=coordinator).aexists()

    async def test_a_targets_references_add_to_the_batchs_for_its_run_only(self, member_user):
        patcher, mock_task = _patch_run_job_task(side_effect=[await _make_db_task_result() for _ in range(2)])
        with patcher:
            result = await asubmit_batch_runs(
                user=member_user,
                prompt="p",
                repos=[
                    RepoTarget(repo_id="a/b", references=(RefIn(key="DAIV-1V", provider="sentry"),)),
                    RepoTarget(repo_id="a/c"),
                ],
                trigger_type=SessionOrigin.API_JOB,
                references=[RefIn(key="PROJ-1", provider="jira")],
            )

        keys = {}
        for run in result.runs:
            session = await Session.objects.aget(pk=run.session_id)
            keys[run.repo_id] = sorted(ref.key for ref in session.external_references())
        assert keys == {"a/b": ["DAIV-1V", "PROJ-1"], "a/c": ["PROJ-1"]}

    async def test_a_waiting_target_is_created_queued_and_left_for_the_queue(self, member_user):
        awaited = await Run.objects.acreate(
            session=await Session.objects.acreate(
                thread_id=str(uuid.uuid4()), origin=SessionOrigin.API_JOB, repo_id="acme/coord"
            ),
            trigger_type=SessionOrigin.API_JOB,
            repo_id="acme/coord",
            status=RunStatus.RUNNING,
        )
        patcher, mock_task = _patch_run_job_task()
        with patcher:
            result = await asubmit_batch_runs(
                user=member_user,
                prompt="p",
                repos=[RepoTarget(repo_id="acme/coord", ref="feat/x", waits_for_run_id=awaited.pk)],
                trigger_type=SessionOrigin.DELEGATED_JOB,
            )

        mock_task.aenqueue.assert_not_called()
        [run] = result.runs
        assert (run.status, run.waits_for_id) == (RunStatus.QUEUED, awaited.pk)


# ---------------------------------------------------------------------------
# Batch title task tests (ported from TestBatchTitleEnqueue)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestBatchTitleEnqueue:
    """One title task per batch — not one per run."""

    def test_single_batch_title_task_enqueued_for_n_repos(self, member_user, mock_generate_title_task):
        async def _aenqueue(**kwargs):
            return await _atask_result_row(uuid.uuid4())

        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = _aenqueue
            repos = [RepoTarget(repo_id=f"o/r{i}", ref="") for i in range(4)]
            result = submit_batch_runs(
                user=member_user, prompt="add login", repos=repos, trigger_type=SessionOrigin.UI_JOB
            )

        assert len(result.runs) == 4
        mock_generate_title_task.aenqueue.assert_awaited_once()
        call_kwargs = mock_generate_title_task.aenqueue.await_args.kwargs
        assert call_kwargs["batch_id"] == str(result.batch_id)
        assert call_kwargs["prompt"] == "add login"

    def test_no_title_task_for_schedule_trigger(self, member_user, mock_generate_title_task):
        from schedules.models import Frequency, ScheduledJob

        schedule = ScheduledJob.objects.create(
            user=member_user,
            name="s",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.DAILY,
            time="12:00",
        )
        fake = _task_result_row(uuid.uuid4())
        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = mock.AsyncMock(return_value=fake)
            submit_batch_runs(
                user=member_user,
                prompt="p",
                repos=[RepoTarget(repo_id="x/y", ref="")],
                trigger_type=SessionOrigin.SCHEDULE,
                scheduled_job=schedule,
            )
        mock_generate_title_task.aenqueue.assert_not_called()

    def test_no_title_task_when_no_runs_created(self, member_user, mock_generate_title_task):
        async def _aenqueue_fails(**kwargs):
            raise RuntimeError("queue down")

        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = _aenqueue_fails
            result = submit_batch_runs(
                user=member_user,
                prompt="p",
                repos=[RepoTarget(repo_id="o/r", ref="")],
                trigger_type=SessionOrigin.UI_JOB,
            )

        assert result.runs == []
        mock_generate_title_task.aenqueue.assert_not_called()

    def test_title_enqueue_failure_does_not_abort_batch(self, member_user, mock_generate_title_task):
        """Enqueue failures for the (best-effort) title task must not raise to the caller."""
        mock_generate_title_task.aenqueue = mock.AsyncMock(side_effect=RuntimeError("title queue down"))

        async def _aenqueue(**kwargs):
            return await _atask_result_row(uuid.uuid4())

        with mock.patch("sessions.queue.run_job_task") as m_task:
            m_task.aenqueue = _aenqueue
            result = submit_batch_runs(
                user=member_user,
                prompt="add login",
                repos=[RepoTarget(repo_id=f"o/r{i}", ref="") for i in range(3)],
                trigger_type=SessionOrigin.UI_JOB,
            )

        assert len(result.runs) == 3
        assert result.failed == []
        mock_generate_title_task.aenqueue.assert_awaited_once()


# ---------------------------------------------------------------------------
# Thread/session continuation tests (ported from TestThreadContinuation)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestSessionContinuation:
    async def test_reuses_supplied_thread_id(self, member_user):
        thread = str(uuid.uuid4())
        fake_task = await _make_db_task_result()
        patcher, mock_task = _patch_run_job_task()
        mock_task.aenqueue.return_value = fake_task
        with patcher:
            result = await asubmit_batch_runs(
                user=member_user,
                prompt="follow-up",
                repos=[RepoTarget(repo_id="acme/api", ref="")],
                trigger_type=SessionOrigin.API_JOB,
                thread_id=thread,
            )
        run = result.runs[0]
        assert str(run.session_id) == thread

    async def test_multi_repo_with_thread_id_raises(self, member_user):
        thread = str(uuid.uuid4())
        with pytest.raises(ValueError, match="exactly one repo"):
            await asubmit_batch_runs(
                user=member_user,
                prompt="p",
                repos=[RepoTarget(repo_id="a/b", ref=""), RepoTarget(repo_id="c/d", ref="")],
                trigger_type=SessionOrigin.API_JOB,
                thread_id=thread,
            )

    async def test_prior_terminal_creates_ready_and_enqueues(self, member_user):
        thread = str(uuid.uuid4())
        # Create the session and a prior terminal Run
        session = await Session.objects.acreate(thread_id=thread, origin=SessionOrigin.API_JOB, repo_id="acme/api")
        await Run.objects.acreate(
            session=session,
            trigger_type=SessionOrigin.API_JOB,
            repo_id="acme/api",
            status=RunStatus.SUCCESSFUL,
            user=member_user,
        )
        fake_task = await _make_db_task_result()
        patcher, mock_task = _patch_run_job_task()
        mock_task.aenqueue.return_value = fake_task
        with patcher:
            result = await asubmit_batch_runs(
                user=member_user,
                prompt="follow-up",
                repos=[RepoTarget(repo_id="acme/api", ref="")],
                trigger_type=SessionOrigin.API_JOB,
                thread_id=thread,
            )
        run = result.runs[0]
        assert run.status == RunStatus.READY
        mock_task.aenqueue.assert_called_once()

    async def test_prior_non_terminal_creates_queued_and_skips_enqueue(self, member_user):
        thread = str(uuid.uuid4())
        session = await Session.objects.acreate(thread_id=thread, origin=SessionOrigin.API_JOB, repo_id="acme/api")
        await Run.objects.acreate(
            session=session,
            trigger_type=SessionOrigin.API_JOB,
            repo_id="acme/api",
            status=RunStatus.RUNNING,
            user=member_user,
        )
        patcher, mock_task = _patch_run_job_task()
        with patcher:
            result = await asubmit_batch_runs(
                user=member_user,
                prompt="follow-up",
                repos=[RepoTarget(repo_id="acme/api", ref="")],
                trigger_type=SessionOrigin.API_JOB,
                thread_id=thread,
            )
        run = result.runs[0]
        assert run.status == RunStatus.QUEUED
        assert run.task_result_id is None
        mock_task.aenqueue.assert_not_called()

    async def test_asubmit_batch_runs_stores_and_forwards_overrides(self, member_user):
        fake_task = await _make_db_task_result()
        patcher, mock_task = _patch_run_job_task()
        mock_task.aenqueue.return_value = fake_task
        with patcher:
            result = await asubmit_batch_runs(
                user=member_user,
                prompt="do thing",
                repos=[RepoTarget(repo_id="acme/x", ref="main")],
                agent_model="openrouter:anthropic/claude-haiku-4.5",
                agent_thinking_level="low",
                trigger_type=SessionOrigin.UI_JOB,
            )

        assert result.runs[0].agent_model == "openrouter:anthropic/claude-haiku-4.5"
        assert result.runs[0].agent_thinking_level == "low"
        enqueue_kwargs = mock_task.aenqueue.call_args.kwargs
        assert enqueue_kwargs["agent_model"] == "openrouter:anthropic/claude-haiku-4.5"
        assert enqueue_kwargs["agent_thinking_level"] == "low"
        assert "use_max" not in enqueue_kwargs

    async def test_asubmit_batch_runs_empty_overrides_pass_none_to_aenqueue(self, member_user):
        fake_task = await _make_db_task_result()
        patcher, mock_task = _patch_run_job_task()
        mock_task.aenqueue.return_value = fake_task
        with patcher:
            await asubmit_batch_runs(
                user=member_user,
                prompt="do thing",
                repos=[RepoTarget(repo_id="acme/x", ref="")],
                trigger_type=SessionOrigin.UI_JOB,
            )

        enqueue_kwargs = mock_task.aenqueue.call_args.kwargs
        assert enqueue_kwargs["agent_model"] is None
        assert enqueue_kwargs["agent_thinking_level"] is None
        assert "use_max" not in enqueue_kwargs

    @pytest.mark.parametrize(
        ("trigger_type", "expected"), [(SessionOrigin.UI_JOB, True), (SessionOrigin.SCHEDULE, False)]
    )
    async def test_asubmit_batch_runs_only_lets_attended_runs_ask(self, member_user, trigger_type, expected):
        fake_task = await _make_db_task_result()
        patcher, mock_task = _patch_run_job_task()
        mock_task.aenqueue.return_value = fake_task
        with patcher:
            await asubmit_batch_runs(
                user=member_user,
                prompt="do thing",
                repos=[RepoTarget(repo_id="acme/x", ref="")],
                trigger_type=trigger_type,
            )

        assert mock_task.aenqueue.call_args.kwargs["ask_user_enabled"] is expected

    @pytest.mark.parametrize("failure", ["enqueue", "link"])
    async def test_a_follow_up_that_could_not_start_is_reported_and_never_starts_later(self, member_user, failure):
        thread = str(uuid.uuid4())
        await Session.objects.acreate(thread_id=thread, origin=SessionOrigin.API_JOB, repo_id="acme/api")
        side_effect = [RuntimeError("broker down")] if failure == "enqueue" else [MagicMock(id=uuid.uuid4())]
        patcher, _mock_task = _patch_run_job_task(side_effect=side_effect)
        with patcher:
            result = await asubmit_batch_runs(
                user=member_user,
                prompt="follow-up",
                repos=[RepoTarget(repo_id="acme/api", ref="")],
                trigger_type=SessionOrigin.API_JOB,
                thread_id=thread,
            )

        assert result.runs == []
        assert [failure.error for failure in result.failed] == ["FollowUpNotStarted: not_started"]
        event = await InboxEvent.objects.aget(session_id=thread)
        failed_run = await Run.objects.aget(session_id=thread)
        assert (event.state, event.failure, event.run_id) == (EventState.FAILED, EventFailure.RUN_FAILED, failed_run.pk)
        assert failed_run.status == RunStatus.FAILED
        assert (await Session.objects.aget(pk=thread)).active_run_id is None

    async def test_a_follow_up_whose_drain_lost_the_slot_joins_the_next_run(self, member_user):
        thread = str(uuid.uuid4())
        await Session.objects.acreate(thread_id=thread, origin=SessionOrigin.API_JOB, repo_id="acme/api")

        def claimed_before_the_drain(drain):
            Session.objects.filter(pk=drain.thread_id).update(active_run_id="chat-run")

        with patch.object(Drain, "start_logged", autospec=True, side_effect=claimed_before_the_drain):
            result = await asubmit_batch_runs(
                user=member_user,
                prompt="follow-up",
                repos=[RepoTarget(repo_id="acme/api", ref="")],
                trigger_type=SessionOrigin.API_JOB,
                thread_id=thread,
            )

        [run] = result.runs
        assert run.status == RunStatus.QUEUED
        event = await InboxEvent.objects.aget(session_id=thread)
        assert (event.state, event.run_id) == (EventState.PENDING, run.pk)

    async def test_a_follow_up_on_another_repository_is_refused(self, member_user):
        thread = str(uuid.uuid4())
        await Session.objects.acreate(thread_id=thread, origin=SessionOrigin.API_JOB, repo_id="acme/api")

        result = await asubmit_batch_runs(
            user=member_user,
            prompt="follow-up",
            repos=[RepoTarget(repo_id="acme/web", ref="")],
            trigger_type=SessionOrigin.API_JOB,
            thread_id=thread,
        )

        assert [failure.error for failure in result.failed] == ["thread_id belongs to the repository acme/api"]
        assert not await InboxEvent.objects.aexists()


# ---------------------------------------------------------------------------
# mcp_overrides stamp tests
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_get_or_create_session_stamps_mcp_overrides():
    from sessions.models import SessionOrigin

    s = await sync_to_async(get_or_create_session)(
        thread_id="t-ov", origin=SessionOrigin.UI_JOB, repo_id="g/r", mcp_overrides={"a": "off"}
    )
    assert s.mcp_overrides == {"a": "off"}


@pytest.mark.django_db(transaction=True)
async def test_get_or_create_session_keeps_an_existing_sessions_mcp_overrides():
    from sessions.models import SessionOrigin

    await sync_to_async(get_or_create_session)(
        thread_id="t-keep", origin=SessionOrigin.UI_JOB, repo_id="g/r", mcp_overrides={"a": "off"}
    )
    again = await sync_to_async(get_or_create_session)(
        thread_id="t-keep", origin=SessionOrigin.UI_JOB, repo_id="g/r", mcp_overrides={"b": "on"}
    )
    assert again.mcp_overrides == {"a": "off"}


# ---------------------------------------------------------------------------
# apersist_session_ref tests (ported from chat/api/test_threads.py)
# ---------------------------------------------------------------------------


def _mr(branch: str) -> MergeRequest:
    return MergeRequest(
        repo_id="a/b",
        merge_request_id=7,
        source_branch=branch,
        target_branch="main",
        title="t",
        description="d",
        author=CodebaseUser(id=1, username="daiv"),
    )


_UNREVIVED_MR = {"lc": 2, "type": "constructor", "id": ["codebase.base", "MergeRequest"], "kwargs": {}}


@pytest.mark.django_db(transaction=True)
async def test_persist_session_ref_updates_when_branch_changed():
    merge_request = _mr("feature-y")
    await Session.objects.acreate(thread_id="t-ref-1", origin=SessionOrigin.CHAT, repo_id="a/b", ref="feature-x")

    await apersist_session_ref(
        thread_id="t-ref-1", current_ref="feature-x", merge_request=merge_request, published=True
    )

    refreshed = await Session.objects.aget(thread_id="t-ref-1")
    assert refreshed.ref == "feature-y"


@pytest.mark.django_db(transaction=True)
async def test_persist_session_ref_follows_a_fork_merge_request_to_its_target_branch():
    merge_request = _mr("patch-1").model_copy(update={"from_fork": True})
    await Session.objects.acreate(thread_id="t-ref-fork", origin=SessionOrigin.CHAT, repo_id="a/b", ref="patch-1")

    await apersist_session_ref(
        thread_id="t-ref-fork", current_ref="patch-1", merge_request=merge_request, published=False
    )

    assert (await Session.objects.aget(thread_id="t-ref-fork")).ref == "main"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("ref", ["", "main"], ids=["unarchived", "fell-back-off-a-deleted-branch"])
async def test_persist_session_ref_stays_off_a_merged_branch_when_nothing_was_published(ref):
    session = await Session.objects.acreate(
        thread_id="t-ref-merged", origin=SessionOrigin.API_JOB, repo_id="a/b", ref=ref
    )
    await amake_merged_ownership(session, "daiv/fix")

    await apersist_session_ref(
        thread_id="t-ref-merged", current_ref="main", merge_request=_mr("daiv/fix"), published=False
    )

    assert (await Session.objects.aget(thread_id="t-ref-merged")).ref == "main"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("published", [True, False])
async def test_persist_session_ref_does_not_put_back_the_branch_that_merged_during_the_run(published):
    session = await Session.objects.acreate(thread_id="t-ref-mid", origin=SessionOrigin.CHAT, repo_id="a/b", ref="")
    await amake_merged_ownership(session, "daiv/fix")

    await apersist_session_ref(
        thread_id="t-ref-mid", current_ref="daiv/fix", merge_request=_mr("daiv/fix"), published=published
    )

    assert (await Session.objects.aget(thread_id="t-ref-mid")).ref == ""


@pytest.mark.django_db(transaction=True)
async def test_persist_session_ref_fills_the_default_branch_after_the_merge_of_one_daiv_never_pushed_to():
    await ArchivedMerge.objects.acreate(repo_id="a/b", merge_request_iid=7)
    await Session.objects.acreate(thread_id="t-ref-theirs", origin=SessionOrigin.CHAT, repo_id="a/b", ref="")

    await apersist_session_ref(
        thread_id="t-ref-theirs", current_ref="main", merge_request=_mr("feat/theirs"), published=False
    )

    assert (await Session.objects.aget(thread_id="t-ref-theirs")).ref == "main"


@pytest.mark.django_db(transaction=True)
async def test_persist_session_ref_follows_a_new_merge_request_in_the_session_of_a_merged_one():
    await ArchivedMerge.objects.acreate(repo_id="a/b", merge_request_iid=3)
    await Session.objects.acreate(
        thread_id="t-ref-next", origin=SessionOrigin.MR_WEBHOOK, repo_id="a/b", ref="", merge_request_iid=3
    )

    await apersist_session_ref(
        thread_id="t-ref-next", current_ref="main", merge_request=_mr("daiv/fix"), published=True
    )

    assert (await Session.objects.aget(thread_id="t-ref-next")).ref == "daiv/fix"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("current_ref", "merge_request", "published"),
    [
        ("feature-x", _mr("feature-x"), True),
        ("main", None, False),
        ("main", {"source_branch": object()}, True),
        ("main", SimpleNamespace(source_branch="feature-y"), True),
        ("main", _UNREVIVED_MR, True),
    ],
    ids=["branch-unchanged", "nothing-published", "branch-not-a-string", "unknown-shape", "did-not-revive"],
)
async def test_persist_session_ref_keeps_a_set_branch_without_a_new_one(current_ref, merge_request, published):
    await Session.objects.acreate(thread_id="t-ref", origin=SessionOrigin.CHAT, repo_id="a/b", ref="feature-x")

    await apersist_session_ref(
        thread_id="t-ref", current_ref=current_ref, merge_request=merge_request, published=published
    )

    refreshed = await Session.objects.aget(thread_id="t-ref")
    assert refreshed.ref == "feature-x"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("current_ref", "merge_request", "published", "expected"),
    [
        ("main", None, False, "main"),
        ("main", _mr("main"), True, "main"),
        ("main", _mr("daiv/fix"), True, "daiv/fix"),
        ("main", None, True, ""),
        ("main", _UNREVIVED_MR, False, ""),
        ("", None, False, ""),
    ],
    ids=[
        "nothing-published",
        "mr-on-the-clone",
        "mr-on-another-branch",
        "published-before-the-mr-opened",
        "did-not-revive",
        "clone-on-a-tag",
    ],
)
async def test_persist_session_ref_fills_a_blank_branch_only_when_known(
    current_ref, merge_request, published, expected
):
    await Session.objects.acreate(thread_id="t-ref-blank", origin=SessionOrigin.API_JOB, repo_id="a/b", ref="")
    await Session.objects.acreate(thread_id="t-ref-other", origin=SessionOrigin.API_JOB, repo_id="a/b", ref="")

    await apersist_session_ref(
        thread_id="t-ref-blank", current_ref=current_ref, merge_request=merge_request, published=published
    )

    assert (await Session.objects.aget(thread_id="t-ref-blank")).ref == expected
    assert (await Session.objects.aget(thread_id="t-ref-other")).ref == ""


@pytest.mark.django_db(transaction=True)
async def test_reset_session_ref_repins_the_row():
    await Session.objects.acreate(thread_id="t-ref-6", origin=SessionOrigin.CHAT, repo_id="a/b", ref="gone")

    await areset_session_ref(thread_id="t-ref-6", new_ref="main")

    refreshed = await Session.objects.aget(thread_id="t-ref-6")
    assert refreshed.ref == "main"


@pytest.mark.django_db(transaction=True)
async def test_get_session_ref_returns_the_working_branch():
    """The read half of the pair: what ``address_issue_task`` clones on a follow-up turn."""
    await Session.objects.acreate(
        thread_id="t-ref-7", origin=SessionOrigin.ISSUE_WEBHOOK, repo_id="a/b", ref="fix/10-update-deps"
    )

    assert await aget_session_ref(thread_id="t-ref-7") == "fix/10-update-deps"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("thread_id", ["t-ref-8", "no-such-session"], ids=["blank-ref", "no-session"])
async def test_get_session_ref_is_empty_when_there_is_no_working_branch(thread_id):
    """``""`` and not ``None``, mirroring the non-null ``Session.ref`` column: a missing row and a
    blank one are the same answer — no working branch — and the caller turns both into the default
    branch via ``ref=effective_ref or None``."""
    await Session.objects.acreate(thread_id="t-ref-8", origin=SessionOrigin.ISSUE_WEBHOOK, repo_id="a/b")

    assert await aget_session_ref(thread_id=thread_id) == ""


@pytest.mark.django_db(transaction=True)
async def test_task_run_is_the_run_linked_to_the_task_result_and_its_current_user(admin_user):
    task_result = await _make_db_task_result()
    run = await acreate_run(trigger_type=SessionOrigin.ISSUE_WEBHOOK, task_result_id=task_result.id, repo_id="a/b")
    await Run.objects.filter(pk=run.pk).aupdate(user=admin_user)

    assert await aget_task_run(task_result.id) == TaskRun(run_id=str(run.pk), user_id=admin_user.pk)


@pytest.mark.django_db(transaction=True)
async def test_a_task_run_only_attributed_to_its_user_acts_as_no_one(admin_user):
    task_result = await _make_db_task_result()
    run = await acreate_run(trigger_type=SessionOrigin.API_JOB, task_result_id=task_result.id, repo_id="a/b")
    await Run.objects.filter(pk=run.pk).aupdate(user=admin_user, acts_as_user=False)

    assert await aget_task_run(task_result.id) == TaskRun(run_id=str(run.pk), user_id=None)


@pytest.mark.django_db(transaction=True)
async def test_task_run_is_empty_when_no_run_is_linked(caplog):
    task_result = await _make_db_task_result()

    assert await aget_task_run(task_result.id) == TaskRun()
    assert f"No run is linked to task result {task_result.id}" in caplog.text


# ---------------------------------------------------------------------------
# external_refs storage tests
# ---------------------------------------------------------------------------


async def _submit_turn(thread_id, references=None, prompt="p", mcp_overrides=None):
    fake_task = await _make_db_task_result()
    patcher, mock_task = _patch_run_job_task()
    mock_task.aenqueue.return_value = fake_task
    with patcher:
        return await asubmit_batch_runs(
            user=None,
            prompt=prompt,
            repos=[RepoTarget(repo_id="g/r")],
            trigger_type=SessionOrigin.MCP_JOB,
            thread_id=thread_id,
            references=references,
            mcp_overrides=mcp_overrides,
        )


@pytest.mark.django_db(transaction=True)
async def test_the_first_submission_stores_deduped_refs_on_the_session():
    thread_id = str(uuid.uuid4())
    await _submit_turn(
        thread_id,
        references=[RefIn(key="PROJ-1", provider="jira", url="https://a"), RefIn(key="PROJ-1", provider="jira")],
    )
    session = await Session.objects.aget(thread_id=thread_id)
    assert session.external_refs == [{"key": "PROJ-1", "provider": "jira", "url": "https://a", "relation": "relates"}]


@pytest.mark.django_db(transaction=True)
async def test_continuation_merges_and_dedupes_refs_once_a_run_takes_it():
    thread_id = str(uuid.uuid4())
    [first] = (await _submit_turn(thread_id, references=[RefIn(key="PROJ-1", provider="jira", url="https://a")])).runs
    await Run.objects.filter(pk=first.pk).aupdate(status=RunStatus.SUCCESSFUL)
    await _submit_turn(
        thread_id,
        references=[
            RefIn(key="PROJ-1", provider="jira", url="https://b", relation="closes"),
            RefIn(key="DAIV-1V", provider="sentry", relation="closes"),
        ],
    )
    session = await Session.objects.aget(thread_id=thread_id)
    assert [ref["key"] for ref in session.external_refs] == ["PROJ-1", "DAIV-1V"]
    assert session.external_refs[0]["url"] == "https://a"


@pytest.mark.django_db(transaction=True)
async def test_a_follow_up_queued_behind_a_busy_session_adds_its_refs_only_when_taken():
    thread_id = str(uuid.uuid4())
    await _submit_turn(thread_id, references=[RefIn(key="PROJ-1", provider="jira")])
    [queued] = (await _submit_turn(thread_id, references=[RefIn(key="DAIV-1V", provider="sentry")])).runs

    assert queued.status == RunStatus.QUEUED
    session = await Session.objects.aget(thread_id=thread_id)
    assert [ref["key"] for ref in session.external_refs] == ["PROJ-1"]


@pytest.mark.django_db(transaction=True)
async def test_a_failed_run_creation_leaves_no_refs_on_the_session():
    """A submission the caller was told failed must leave no memory on the thread — a
    surviving ``closes`` ref would auto-close an issue from the next turn's MR."""
    thread_id = str(uuid.uuid4())
    await _submit_turn(thread_id, references=[RefIn(key="PROJ-1", provider="jira")])
    with patch("sessions.services.Run.objects.create", side_effect=RuntimeError("boom")):
        result = await _submit_turn(thread_id, references=[RefIn(key="GONE-1", provider="sentry", relation="closes")])
    assert len(result.failed) == 1
    session = await Session.objects.aget(thread_id=thread_id)
    assert session.external_refs == [{"key": "PROJ-1", "provider": "jira", "url": "", "relation": "relates"}]


@pytest.mark.django_db(transaction=True)
async def test_a_failed_run_creation_on_a_new_thread_leaves_no_refs():
    """First-turn variant: the seed must not land before the run row exists either."""
    thread_id = str(uuid.uuid4())
    with patch("sessions.services.Run.objects.create", side_effect=RuntimeError("boom")):
        result = await _submit_turn(thread_id, references=[RefIn(key="GONE-1", provider="sentry", relation="closes")])
    assert len(result.failed) == 1
    session = await Session.objects.aget(thread_id=thread_id)
    assert session.external_refs == []


@pytest.mark.django_db(transaction=True)
async def test_a_failed_ref_merge_fails_the_run_instead_of_stranding_it():
    """A merge failure after the READY claim must mark the run FAILED: left READY it holds the
    one-active-per-session claim forever and no recovery command reaps a never-enqueued row."""
    thread_id = str(uuid.uuid4())
    fake_task = await _make_db_task_result()
    patcher, mock_task = _patch_run_job_task()
    mock_task.aenqueue.return_value = fake_task
    with patcher, patch("sessions.services._amerge_session_refs", AsyncMock(side_effect=RuntimeError("bus down"))):
        result = await asubmit_batch_runs(
            user=None,
            prompt="p",
            repos=[RepoTarget(repo_id="g/r")],
            trigger_type=SessionOrigin.MCP_JOB,
            thread_id=thread_id,
            references=[RefIn(key="GONE-1", provider="sentry", relation="closes")],
        )
    assert result.runs == []
    run = await Run.objects.aget(session__thread_id=thread_id)
    assert run.status == RunStatus.FAILED
    assert result.failed[0].error == run.error_message == "refs_merge_failed: RuntimeError: bus down"
    mock_task.aenqueue.assert_not_called()
    session = await Session.objects.aget(thread_id=thread_id)
    assert session.external_refs == []


@pytest.mark.django_db(transaction=True)
async def test_continuation_without_refs_leaves_stored_refs_alone():
    thread_id = str(uuid.uuid4())
    await _submit_turn(thread_id, references=[RefIn(key="PROJ-1", provider="jira")])
    await _submit_turn(thread_id)
    session = await Session.objects.aget(thread_id=thread_id)
    assert session.external_refs == [{"key": "PROJ-1", "provider": "jira", "url": "", "relation": "relates"}]


@pytest.mark.django_db(transaction=True)
async def test_continuation_replaces_the_threads_mcp_overrides():
    thread_id = str(uuid.uuid4())
    await _submit_turn(thread_id, mcp_overrides={"sentry": "off"})
    await Run.objects.filter(session__thread_id=thread_id).aupdate(status=RunStatus.SUCCESSFUL)
    await _submit_turn(thread_id, mcp_overrides={"grafana": "on"})
    session = await Session.objects.aget(thread_id=thread_id)
    assert session.mcp_overrides == {"grafana": "on"}


@pytest.mark.django_db(transaction=True)
async def test_continuation_cannot_change_mcp_overrides_while_another_run_is_unfinished():
    """``run_job_task`` reads the overrides when a run starts, so the unfinished run would pick them up too."""
    thread_id = str(uuid.uuid4())
    await _submit_turn(thread_id, mcp_overrides={"sentry": "off"})
    result = await _submit_turn(thread_id, mcp_overrides={"grafana": "on"})
    assert result.failed[0].error.startswith("mcp_overrides_update_failed: SessionBusyError:")
    session = await Session.objects.aget(thread_id=thread_id)
    assert session.mcp_overrides == {"sentry": "off"}


@pytest.mark.django_db(transaction=True)
async def test_continuation_may_queue_when_it_keeps_the_threads_mcp_overrides():
    thread_id = str(uuid.uuid4())
    await _submit_turn(thread_id, mcp_overrides={"sentry": "off"})
    result = await _submit_turn(thread_id, mcp_overrides={"sentry": "off"})
    assert [run.status for run in result.runs] == [RunStatus.QUEUED]


@pytest.mark.django_db(transaction=True)
async def test_continuation_without_mcp_overrides_keeps_the_threads():
    thread_id = str(uuid.uuid4())
    await _submit_turn(thread_id, mcp_overrides={"sentry": "off"})
    await _submit_turn(thread_id)
    session = await Session.objects.aget(thread_id=thread_id)
    assert session.mcp_overrides == {"sentry": "off"}


@pytest.mark.django_db(transaction=True)
async def test_a_failed_run_creation_leaves_the_threads_mcp_overrides_alone():
    thread_id = str(uuid.uuid4())
    await _submit_turn(thread_id, mcp_overrides={"sentry": "off"})
    with patch("sessions.services.Run.objects.create", side_effect=RuntimeError("boom")):
        result = await _submit_turn(thread_id, mcp_overrides={"grafana": "on"})
    assert len(result.failed) == 1
    session = await Session.objects.aget(thread_id=thread_id)
    assert session.mcp_overrides == {"sentry": "off"}


@pytest.mark.django_db(transaction=True)
async def test_a_failed_mcp_overrides_update_fails_the_follow_up_before_it_is_posted():
    thread_id = str(uuid.uuid4())
    await _submit_turn(thread_id)
    boom = AsyncMock(side_effect=RuntimeError("db down"))
    with patch("sessions.services._aset_session_mcp_overrides", boom):
        result = await _submit_turn(thread_id, mcp_overrides={"grafana": "on"})
    assert result.runs == []
    assert result.failed[0].error == "mcp_overrides_update_failed: RuntimeError: db down"
    assert not await InboxEvent.objects.filter(session_id=thread_id).aexists()


@pytest.mark.django_db(transaction=True)
async def test_a_failed_mcp_overrides_update_leaves_the_threads_refs_alone():
    thread_id = str(uuid.uuid4())
    await _submit_turn(thread_id)
    with patch("sessions.services._aset_session_mcp_overrides", AsyncMock(side_effect=RuntimeError("db down"))):
        await _submit_turn(thread_id, references=[RefIn(key="PROJ-9", provider="jira")], mcp_overrides={"a": "on"})
    session = await Session.objects.aget(thread_id=thread_id)
    assert session.external_refs == []
