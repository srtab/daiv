import logging
from unittest.mock import AsyncMock, Mock, patch

from django.core.cache import cache
from django.tasks import TaskResultStatus

import pytest
from asgiref.sync import sync_to_async
from django_tasks_db.models import DBTaskResult, get_date_max
from sessions.inbox.kinds import SourceKey
from sessions.merge_request_runs.starter import MAX_REQUEUES, Caller, Request, RunRequeue, RunStarter
from sessions.merge_request_runs.tasks import address_merge_request_task
from sessions.models import ReviewEntry, Run, RunStatus, SessionOrigin
from sessions.services import acreate_run

from accounts.models import User
from codebase.base import GitPlatform, Scope
from core.models import SiteConfiguration
from tests.unit_tests.conftest import choose_language
from tests.unit_tests.translation_stub import catalog, shipped


def test_a_users_caller_names_them_alone():
    user = User(pk=4, username="alice")

    assert Caller(user=user).run_fields == {
        "user": user,
        "external_username": "",
        "external_provider": "",
        "external_uid": "",
        "acts_as_user": True,
    }


def test_a_platform_accounts_caller_names_the_account():
    caller = Caller(user=None, provider=GitPlatform.GITHUB, uid=12, username="octo")

    assert caller.run_fields == {
        "user": None,
        "external_username": "octo",
        "external_provider": GitPlatform.GITHUB,
        "external_uid": "12",
        "acts_as_user": True,
    }


def test_a_caller_acts_as_its_user_only_when_it_says_so():
    user = User(pk=4, username="alice")

    assert (Caller(user=user).acting_user, Caller(user=user, acts_as_user=False).acting_user) == (user, None)


@pytest.mark.django_db
async def test_a_given_model_and_environment_replace_the_defaults():
    task = Mock()
    task.get_or_enqueue.return_value = (Mock(id="task-1"), True)
    starter = RunStarter(repo_id="group/repo", scope=Scope.MERGE_REQUEST, iid=7)

    with (
        patch("sessions.merge_request_runs.starter.create_run") as create_run,
        patch("sessions.merge_request_runs.starter.resolve_env_for_run", new=AsyncMock()) as resolve_env,
    ):
        await starter.astart(
            task,
            Caller(user=None),
            use_max=True,
            task_kwargs={},
            trigger_type="api_job",
            title="t",
            reply=None,
            request=Request(
                prompt="p",
                trigger_type="api_job",
                request_key="job:1",
                agent_model="openrouter:x",
                agent_thinking_level="low",
                sandbox_environment_id="env-1",
            ),
        )

    resolve_env.assert_not_awaited()
    assert task.get_or_enqueue.call_args.kwargs["sandbox_environment_id"] == "env-1"
    kwargs = create_run.call_args.kwargs
    assert (kwargs["agent_model"], kwargs["agent_thinking_level"], kwargs["sandbox_environment_id"]) == (
        "openrouter:x",
        "low",
        "env-1",
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("database_task_backend")
@pytest.mark.parametrize(
    ("status", "note_id", "request_key", "started"),
    [
        ("READY", 5, SourceKey.note(5), False),
        ("RUNNING", 5, SourceKey.note(5), False),
        ("SUCCESSFUL", 5, SourceKey.note(5), False),
        ("FAILED", 5, SourceKey.note(5), True),
        ("READY", 6, SourceKey.note(6), True),
        ("READY", 5, SourceKey.review_comment(5), True),
    ],
)
async def test_a_mention_queued_under_its_old_task_path_starts_no_second_run(status, note_id, request_key, started):
    await DBTaskResult.objects.acreate(
        status=status,
        task_path="webhooks.tasks.address_mr_comments_task",
        args_kwargs={
            "args": [],
            "kwargs": {"repo_id": "group/repo", "merge_request_id": 7, "mention_comment_id": "d", "mention_note_id": 5},
        },
        queue_name="default",
        backend_name="default",
        run_after=get_date_max(),
        return_value={},
    )
    starter = RunStarter(repo_id="group/repo", scope=Scope.MERGE_REQUEST, iid=7)

    with patch("sessions.merge_request_runs.starter.resolve_env_for_run", new=AsyncMock(return_value=None)):
        outcome = await starter.astart(
            address_merge_request_task,
            Caller(user=None, username="bob"),
            use_max=False,
            task_kwargs={
                "merge_request_id": 7,
                "request_key": request_key,
                "mention_comment_id": "d",
                "mention_note_id": note_id,
            },
            trigger_type=SessionOrigin.MR_WEBHOOK,
            title="t",
            reply=None,
        )

    assert outcome.started is started
    assert await Run.objects.aexists() is started


async def _interrupted_run(*, task_path: str = address_merge_request_task.module_path, **kwargs) -> Run:
    """A mention run on MR 7 whose task is still running when a worker shutdown stops it."""
    task = await DBTaskResult.objects.acreate(
        status=TaskResultStatus.RUNNING,
        task_path=task_path,
        args_kwargs={
            "args": [],
            "kwargs": {
                "repo_id": "group/repo",
                "thread_id": "t-7",
                "use_max": False,
                "merge_request_id": 7,
                "request_key": SourceKey.note(5),
                "mention_comment_id": "d",
                "mention_note_id": 5,
            }
            | kwargs,
        },
        queue_name="default",
        backend_name="default",
        run_after=get_date_max(),
        return_value={},
    )
    return await acreate_run(
        trigger_type=SessionOrigin.MR_WEBHOOK,
        task_result_id=task.id,
        thread_id="t-7",
        repo_id="group/repo",
        ref="feature",
        agent_model="openrouter:x",
        agent_thinking_level="low",
        merge_request_iid=7,
        external_username="bob",
        external_provider=GitPlatform.GITLAB,
        external_uid="12",
        acts_as_user=False,
        title="Fix it",
        status=RunStatus.RUNNING,
    )


async def _task_result(run: Run):
    return (await DBTaskResult.objects.aget(id=run.task_result_id)).task_result


async def _requeue(run: Run) -> bool:
    return await RunRequeue(await _task_result(run)).arequeue()


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("database_task_backend")
async def test_a_requeue_enqueues_the_task_again_with_a_copy_of_its_run(caplog):
    interrupted = await _interrupted_run()

    with caplog.at_level(logging.WARNING, logger="daiv.sessions"):
        assert await _requeue(interrupted) is True

    requeued = await Run.objects.exclude(pk=interrupted.pk).aget()
    copied = ["session_id", "trigger_type", "repo_id", "ref", "agent_model", "agent_thinking_level"]
    copied += ["merge_request_iid", "external_username", "external_provider", "external_uid", "acts_as_user", "title"]
    assert [getattr(requeued, name) for name in copied] == [getattr(interrupted, name) for name in copied]
    assert requeued.status == RunStatus.READY
    new_task = await DBTaskResult.objects.aget(id=requeued.task_result_id)
    old_task = await DBTaskResult.objects.aget(id=interrupted.task_result_id)
    assert new_task.status == TaskResultStatus.READY
    assert new_task.args_kwargs["kwargs"] == old_task.args_kwargs["kwargs"] | {"requeues": 1}
    assert f"run_id={requeued.pk}" in caplog.text


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("database_task_backend")
async def test_a_requeued_review_reviews_again():
    interrupted = await _interrupted_run()
    await ReviewEntry.objects.acreate(run=interrupted, repo_id="group/repo", merge_request_iid=7, sha="abc")

    await _requeue(interrupted)

    requeued = await Run.objects.exclude(pk=interrupted.pk).aget()
    entry = await ReviewEntry.objects.aget()
    assert (entry.run_id, entry.repo_id, entry.merge_request_iid, entry.sha) == (requeued.pk, "group/repo", 7, "abc")


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("database_task_backend")
async def test_the_run_a_requeue_replaces_is_never_classified():
    interrupted = await _interrupted_run()

    await _requeue(interrupted)

    await interrupted.arefresh_from_db()
    assert interrupted.classify_eligible is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("database_task_backend")
async def test_a_requeue_of_a_task_under_its_old_path_keeps_that_path():
    interrupted = await _interrupted_run(task_path="webhooks.tasks.address_mr_comments_task", request_key=None)

    await _requeue(interrupted)

    requeued = await Run.objects.exclude(pk=interrupted.pk).aget()
    new_task = await DBTaskResult.objects.aget(id=requeued.task_result_id)
    assert new_task.task_path == "webhooks.tasks.address_mr_comments_task"
    assert new_task.args_kwargs["kwargs"]["requeues"] == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("database_task_backend")
async def test_a_trigger_requeued_too_often_stays_stopped():
    interrupted = await _interrupted_run(requeues=MAX_REQUEUES)

    assert await _requeue(interrupted) is False

    assert await Run.objects.acount() == 1
    assert await DBTaskResult.objects.acount() == 1
    await interrupted.arefresh_from_db()
    assert interrupted.classify_eligible is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("database_task_backend")
async def test_a_requeue_leaves_the_trigger_to_another_queued_task_with_its_key(caplog):
    interrupted = await _interrupted_run()
    old_task = await DBTaskResult.objects.aget(id=interrupted.task_result_id)
    queued = await DBTaskResult.objects.acreate(
        **{
            field: getattr(old_task, field)
            for field in ("task_path", "args_kwargs", "queue_name", "backend_name", "run_after", "priority")
        },
        status=TaskResultStatus.READY,
    )

    with caplog.at_level(logging.WARNING, logger="daiv.sessions"):
        assert await _requeue(interrupted) is True

    assert await Run.objects.acount() == 1
    assert f"task {queued.id} with its key answers it" in caplog.text


@pytest.mark.django_db(transaction=True)
async def test_an_archived_reply_to_a_caller_with_no_platform_username_mentions_no_one(service_account):
    await cache.aclear()
    replies = []

    await RunStarter.areply_archived(replies.append, Caller(user=service_account), "t-archived", note_id=None)

    [reply] = replies
    assert reply.startswith("This session is archived, so I won't act on this. Anyone who can run DAIV on")


ARCHIVED_REPLY = (
    "@%(username)s This session is archived, so I won't act on this. Anyone who can run DAIV on this repository can "
    "unarchive it: %(url)s"
)


@pytest.mark.django_db(transaction=True)
class TestArchivedReplyLanguage:
    """The archived reply is in the instance default, whatever language the person who asked reads."""

    PT = shipped("agent_sessions")

    async def _reply(self, caller: Caller) -> str:
        await cache.aclear()
        replies = []
        with catalog(self.PT, code="pt"):
            await RunStarter.areply_archived(replies.append, caller, "t-archived", note_id=None)
        [reply] = replies
        return reply

    @pytest.mark.usefixtures("portuguese_default")
    async def test_it_is_in_the_instance_default(self):
        reply = await self._reply(Caller(user=None, username="ana"))

        assert reply.startswith(self.PT[ARCHIVED_REPLY].split("%(url)s")[0] % {"username": "ana"})

    async def test_a_requester_who_reads_portuguese_is_answered_in_an_english_instance_default(self, member_user):
        await sync_to_async(choose_language)(member_user, "pt")

        reply = await self._reply(Caller(user=member_user, username="ana"))

        assert reply.startswith("@ana This session is archived")

    async def test_an_unreadable_configuration_answers_in_english_and_logs_an_error(self, caplog):
        with patch.object(SiteConfiguration, "_fetch_from_cache_or_db", side_effect=ConnectionError("cache down")):
            reply = await self._reply(Caller(user=None, username="ana"))

        assert reply.startswith("@ana This session is archived")
        assert any(
            record.levelno == logging.ERROR and "Could not read the instance default" in record.getMessage()
            for record in caplog.records
        )
