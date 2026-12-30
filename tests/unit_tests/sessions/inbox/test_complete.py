from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.utils import timezone

import pytest
from asgiref.sync import sync_to_async
from sessions.executor.lock import DEAD_RUN_MESSAGE, stale_cutoff
from sessions.inbox.complete import ANSWERED_IN_ANOTHER_THREAD, MAX_EVENT_ATTEMPTS, MergeRequestReplies, RunEnd
from sessions.inbox.drain import Drain
from sessions.models import (
    EventFailure,
    EventKind,
    EventState,
    InboxEvent,
    MergeRequestOwnership,
    Run,
    RunStatus,
    Session,
    SessionOrigin,
)
from sessions.queue import ENQUEUE_FAILED_PREFIX

from codebase.base import GitPlatform
from codebase.clients.base import CommentThread
from core.constants import INTERRUPTED_MESSAGE, PROMPT_HOOKS_NEVER_STARTED_MESSAGE
from tests.unit_tests.sessions.conftest import make_task_result
from tests.unit_tests.sessions.inbox.conftest import (
    amake_event,
    amake_session,
    make_leg_session,
    mention_payload,
    post_leg_follow_up,
)
from tests.unit_tests.translation_stub import catalog, shipped

pytestmark = pytest.mark.django_db(transaction=True)

CI_SUMMARY = "The failure is a GitHub auth error, not the change; I pushed nothing."


async def _run_with_event(status: str, *, attempts: int = 0, **run_fields) -> tuple[Run, InboxEvent]:
    session = await amake_session()
    run = await Run.objects.acreate(
        session=session, trigger_type=SessionOrigin.PIPELINE_WEBHOOK, repo_id=session.repo_id, status=status,
        **run_fields,
    )  # fmt: skip
    event = await amake_event(session, EventKind.CI_FAILED, run=run, state=EventState.TAKEN, attempts=attempts)
    return run, event


async def _stale_slot(run: Run) -> None:
    await Session.objects.filter(pk=run.session_id).aupdate(
        active_run_id=str(run.pk), last_active_at=stale_cutoff() - timedelta(minutes=1)
    )


async def _state(event: InboxEvent) -> InboxEvent:
    return await InboxEvent.objects.aget(pk=event.pk)


class TestOutcomes:
    @pytest.mark.parametrize("status", [RunStatus.SUCCESSFUL, RunStatus.WAITING_INPUT])
    async def test_a_run_that_did_its_job_handles_its_events(self, drain, status):
        run, event = await _run_with_event(status)

        await RunEnd(run).aon_run_ended()

        assert (await _state(event)).state == EventState.HANDLED
        assert [call.args[0].thread_id for call in drain.call_args_list] == [run.session_id]

    async def test_a_run_its_owner_stopped_dismisses_its_events(self, drain):
        run, event = await _run_with_event(RunStatus.FAILED, cancel_requested_at=timezone.now())

        await RunEnd(run).aon_run_ended()

        assert (await _state(event)).state == EventState.DISMISSED
        assert [call.args[0].thread_id for call in drain.call_args_list] == [run.session_id]

    async def test_a_failed_run_puts_its_events_back_for_another_attempt(self, drain):
        run, event = await _run_with_event(RunStatus.FAILED)

        await RunEnd(run).aon_run_ended()

        stored = await _state(event)
        assert (stored.state, stored.attempts, stored.run_id) == (EventState.PENDING, 1, None)
        assert stored.payload["tried_runs"] == [str(run.pk)]
        assert [call.args[0].thread_id for call in drain.call_args_list] == [run.session_id]

    async def test_a_run_its_worker_shutdown_interrupted_puts_its_events_back_without_spending_an_attempt(self, drain):
        task_result = await sync_to_async(make_task_result)(status="FAILED")
        attempts = MAX_EVENT_ATTEMPTS - 1
        run, event = await _run_with_event(
            RunStatus.FAILED, attempts=attempts, task_result=task_result, error_message=INTERRUPTED_MESSAGE
        )

        await RunEnd(run).aon_run_ended()

        stored = await _state(event)
        assert (stored.state, stored.attempts, stored.run_id) == (EventState.PENDING, attempts, None)
        assert "tried_runs" not in stored.payload
        assert [call.args[0].thread_id for call in drain.call_args_list] == [run.session_id]

    async def test_the_last_attempt_fails_the_events_and_logs(self, drain, caplog):
        run, event = await _run_with_event(RunStatus.FAILED, attempts=MAX_EVENT_ATTEMPTS - 1)

        with caplog.at_level("ERROR", logger="daiv.sessions"):
            await RunEnd(run).aon_run_ended()

        stored = await _state(event)
        assert (stored.state, stored.failure) == (EventState.FAILED, EventFailure.RETRIES_EXHAUSTED)
        assert stored.attempts == MAX_EVENT_ATTEMPTS
        assert "failed after 3 attempts" in caplog.text
        assert [call.args[0].thread_id for call in drain.call_args_list] == [run.session_id]

    async def test_a_ci_failure_no_run_could_examine_leaves_its_commit_unexamined(self, drain):
        """So a re-run pipeline on that commit can wake the session again."""
        run, event = await _run_with_event(RunStatus.FAILED, attempts=MAX_EVENT_ATTEMPTS - 1)
        sha = event.payload["sha"]
        await InboxEvent.objects.filter(pk=event.pk).aupdate(merge_request_iid=9)
        ownership = await MergeRequestOwnership.objects.acreate(
            repo_id=run.repo_id, merge_request_iid=9, session_id=run.session_id, source_branch="x", attempts=1,
            last_examined_sha=sha,
        )  # fmt: skip

        await RunEnd(run).aon_run_ended()

        await ownership.arefresh_from_db()
        assert (ownership.attempts, ownership.last_examined_sha) == (1, "")

    async def test_a_run_whose_drain_failed_to_enqueue_it_spends_an_attempt_and_leaves_the_drain_to_the_sweep(
        self, drain
    ):
        run, event = await _run_with_event(
            RunStatus.FAILED, error_message=f"{ENQUEUE_FAILED_PREFIX}: RuntimeError: broker down"
        )

        await RunEnd(run).aon_run_ended(drain=False)

        stored = await _state(event)
        assert (stored.state, stored.attempts, stored.run_id) == (EventState.PENDING, 1, None)
        drain.assert_not_called()

    async def test_events_the_run_did_not_take_are_left_alone(self, drain):
        run, _ = await _run_with_event(RunStatus.FAILED)
        pending = await amake_event(await Session.objects.aget(pk=run.session_id), EventKind.NOTICE, run=run)

        await RunEnd(run).aon_run_ended()

        assert (await _state(pending)).attempts == 0

    async def test_a_settling_failure_is_logged_and_still_drains(self, drain, caplog):
        run, _ = await _run_with_event(RunStatus.SUCCESSFUL)

        with (
            patch.object(RunEnd, "settle_events", side_effect=RuntimeError("db down")),
            caplog.at_level("ERROR", logger="daiv.sessions"),
        ):
            await RunEnd(run).aon_run_ended()

        assert "settling the events" in caplog.text
        assert [call.args[0].thread_id for call in drain.call_args_list] == [run.session_id]


class TestSlot:
    async def test_a_run_stopped_before_its_task_ran_frees_the_slot_the_drain_claimed(self, drain):
        run, event = await _run_with_event(RunStatus.READY)
        await Session.objects.filter(pk=run.session_id).aupdate(active_run_id=str(run.pk))

        assert await sync_to_async(Run.objects.cancel)(run) is True

        assert (await Session.objects.aget(pk=run.session_id)).active_run_id is None
        assert (await _state(event)).state == EventState.DISMISSED
        assert [call.args[0].thread_id for call in drain.call_args_list] == [run.session_id]

    async def test_another_holders_slot_is_left_alone(self, drain):
        run, _ = await _run_with_event(RunStatus.FAILED)
        await Session.objects.filter(pk=run.session_id).aupdate(active_run_id="chat-run")

        await RunEnd(run).aon_run_ended()

        assert (await Session.objects.aget(pk=run.session_id)).active_run_id == "chat-run"


class TestRecoverStaleEvents:
    async def test_events_of_a_run_that_died_with_its_slot_are_retried(self):
        run, event = await _run_with_event(RunStatus.RUNNING)
        await _stale_slot(run)

        assert await _recover() == 1

        stored = await _state(event)
        assert (stored.state, stored.attempts) == (EventState.PENDING, 1)

    async def test_events_of_a_run_that_ended_unsettled_follow_its_outcome(self):
        run, event = await _run_with_event(RunStatus.SUCCESSFUL)
        await Session.objects.filter(pk=run.session_id).aupdate(last_active_at=stale_cutoff() - timedelta(minutes=1))

        assert await _recover() == 1

        assert (await _state(event)).state == EventState.HANDLED

    async def test_events_on_a_live_slot_are_left_alone(self):
        run, event = await _run_with_event(RunStatus.RUNNING)

        assert await _recover() == 0

        assert (await _state(event)).state == EventState.TAKEN


async def _recover() -> int:
    return await sync_to_async(RunEnd.recover_stale_events)()


class TestOwnerlessCiReport:
    @pytest.fixture
    def client(self):
        client = MagicMock()
        client.current_user.username = "daiv"
        with patch("codebase.clients.RepoClient.create_instance", return_value=client):
            yield client

    async def _ci_run(
        self, *, user=None, status=RunStatus.SUCCESSFUL, wake=True, attempts=0, summary=CI_SUMMARY, **run_fields
    ) -> Run:
        session = await amake_session(user=user)
        run = await Run.objects.acreate(
            session=session, trigger_type=SessionOrigin.PIPELINE_WEBHOOK, repo_id=session.repo_id, status=status,
            result_summary=summary, **run_fields,
        )  # fmt: skip
        await amake_event(
            session, EventKind.CI_FAILED, run=run, state=EventState.TAKEN, merge_request_iid=9, wake=wake,
            attempts=attempts,
        )  # fmt: skip
        return run

    async def test_a_session_without_a_user_gets_the_summary_on_the_merge_request(self, drain, client):
        run = await self._ci_run()

        await RunEnd(run).aon_run_ended()

        client.create_merge_request_comment.assert_called_once_with("group/repo", 9, CI_SUMMARY)

    async def test_a_question_goes_on_the_merge_request_with_how_to_answer_it(self, drain, client):
        run = await self._ci_run(status=RunStatus.WAITING_INPUT, summary="Should I pin the auth action instead?")

        await RunEnd(run).aon_run_ended()

        (repo_id, iid, body), _ = client.create_merge_request_comment.call_args
        assert (repo_id, iid) == ("group/repo", 9)
        assert body.startswith("Should I pin the auth action instead?")
        assert body.endswith("\n\nReply mentioning @daiv with your answer.")

    async def test_a_ci_failure_no_run_could_fix_gets_the_failure_note_once_it_fails_for_good(self, drain, client):
        run = await self._ci_run(
            status=RunStatus.FAILED, attempts=MAX_EVENT_ATTEMPTS - 1, error_message="RuntimeError: token=s3cr3t"
        )

        await RunEnd(run).aon_run_ended()

        client.create_merge_request_comment.assert_called_once()
        (repo_id, iid, body), _ = client.create_merge_request_comment.call_args
        assert (repo_id, iid) == ("group/repo", 9)
        assert "An unexpected error occurred" in body
        assert "s3cr3t" not in body

    @pytest.mark.parametrize(
        ("owned", "status", "wake", "attempts"),
        [
            (True, RunStatus.SUCCESSFUL, True, 0),
            (True, RunStatus.FAILED, True, MAX_EVENT_ATTEMPTS - 1),
            (False, RunStatus.SUCCESSFUL, False, 0),
            (False, RunStatus.FAILED, True, 0),
        ],
        ids=["owned", "owned-and-failed-for-good", "not-woken-by-ci", "failed-with-attempts-left"],
    )
    async def test_otherwise_nothing_is_posted(self, drain, client, member_user, owned, status, wake, attempts):
        run = await self._ci_run(user=member_user if owned else None, status=status, wake=wake, attempts=attempts)

        await RunEnd(run).aon_run_ended()

        client.create_merge_request_comment.assert_not_called()

    @pytest.mark.parametrize(
        ("status", "attempts", "state"),
        [
            (RunStatus.SUCCESSFUL, 0, EventState.HANDLED),
            (RunStatus.WAITING_INPUT, 0, EventState.HANDLED),
            (RunStatus.FAILED, MAX_EVENT_ATTEMPTS - 1, EventState.FAILED),
        ],
        ids=["summary", "question", "failure-note"],
    )
    async def test_a_failed_post_is_logged_and_changes_no_event(self, drain, client, caplog, status, attempts, state):
        run = await self._ci_run(status=status, attempts=attempts)
        client.create_merge_request_comment.side_effect = RuntimeError("platform down")

        with caplog.at_level("ERROR", logger="daiv.sessions"):
            await RunEnd(run).aon_run_ended()

        assert "could not comment on" in caplog.text
        assert caplog.records[-1].exc_info is not None
        assert (
            await InboxEvent.objects.filter(state=state, attempts=attempts + (status == RunStatus.FAILED)).acount() == 1
        )

    def test_one_failed_comment_does_not_stop_the_others(self, client, caplog):
        client.create_merge_request_comment.side_effect = [RuntimeError("platform down"), None]

        with caplog.at_level("ERROR", logger="daiv.sessions"):
            MergeRequestReplies.comment_on_merge_requests(
                [("group/repo", 2), ("group/repo", 1)], lambda replies: "body"
            )

        assert [call.args[1] for call in client.create_merge_request_comment.call_args_list] == [1, 2]
        assert "could not comment on group/repo!1" in caplog.text

    def test_one_failed_client_creation_does_not_stop_the_others(self, caplog):
        client = MagicMock()
        client.current_user.username = "daiv"

        with (
            patch("codebase.clients.RepoClient.create_instance", side_effect=[RuntimeError("platform down"), client]),
            caplog.at_level("ERROR", logger="daiv.sessions"),
        ):
            MergeRequestReplies.comment_on_merge_requests(
                [("group/repo", 2), ("group/repo", 1)], lambda replies: "body"
            )

        assert [call.args[1] for call in client.create_merge_request_comment.call_args_list] == [2]
        assert "could not comment on group/repo!1" in caplog.text


class TestDelegatedNoPush:
    async def _ci_run(
        self,
        *,
        pushed_sha: str = "",
        sibling_pushed_shas: tuple[str, ...] = (),
        parent: bool = True,
        status=RunStatus.SUCCESSFUL,
        attempts: int = 0,
    ) -> Run:
        coordinator = await amake_session(repo_id="group/coordinator") if parent else None
        session = await amake_session(parent=coordinator)
        run = await Run.objects.acreate(
            session=session, trigger_type=SessionOrigin.PIPELINE_WEBHOOK, repo_id=session.repo_id, status=status,
            pushed_sha=pushed_sha, sibling_pushed_shas=list(sibling_pushed_shas),
        )  # fmt: skip
        await amake_event(
            session, EventKind.CI_FAILED, run=run, state=EventState.TAKEN, merge_request_iid=9, attempts=attempts
        )
        return run

    async def test_a_ci_run_that_pushed_nothing_is_remembered_by_the_parent(self, drain):
        run = await self._ci_run()
        session = await Session.objects.aget(pk=run.session_id)

        await RunEnd(run).aon_run_ended()

        event = await InboxEvent.objects.aget(session_id=session.parent_id)
        assert (event.kind, event.wake, event.source_key) == (
            EventKind.DELEGATED_CI_OUTCOME, False, f"child-ci:{session.thread_id}:830724:no_push",
        )  # fmt: skip
        assert event.payload == {
            "child_thread_id": session.thread_id,
            "merge_request_iid": 9,
            "outcome": "no_push",
            "web_url": "https://gitlab.example/pipelines/830724",
        }

    async def test_a_ci_run_that_asked_a_question_and_pushed_nothing_is_remembered_by_the_parent(self, drain):
        run = await self._ci_run(status=RunStatus.WAITING_INPUT)
        session = await Session.objects.aget(pk=run.session_id)

        await RunEnd(run).aon_run_ended()

        event = await InboxEvent.objects.aget(session_id=session.parent_id)
        assert (event.kind, event.payload["outcome"]) == (EventKind.DELEGATED_CI_OUTCOME, "no_push")

    async def test_a_ci_failure_no_run_could_fix_is_remembered_by_the_parent_once_it_fails_for_good(self, drain):
        run = await self._ci_run(status=RunStatus.FAILED, attempts=MAX_EVENT_ATTEMPTS - 1)
        session = await Session.objects.aget(pk=run.session_id)

        await RunEnd(run).aon_run_ended()

        event = await InboxEvent.objects.aget(session_id=session.parent_id)
        assert (event.kind, event.source_key) == (
            EventKind.DELEGATED_CI_OUTCOME, f"child-ci:{session.thread_id}:830724:no_push",
        )  # fmt: skip

    async def test_a_ci_failure_whose_run_died_with_its_slot_is_remembered_by_the_parent_once_it_fails_for_good(self):
        run = await self._ci_run(status=RunStatus.RUNNING, attempts=MAX_EVENT_ATTEMPTS - 1)
        session = await Session.objects.aget(pk=run.session_id)
        await _stale_slot(run)

        with patch.object(Drain, "start_logged"):
            await _recover()

        event = await InboxEvent.objects.aget(session_id=session.parent_id)
        assert (event.kind, event.payload["outcome"]) == (EventKind.DELEGATED_CI_OUTCOME, "no_push")

    @pytest.mark.parametrize(
        ("fields"),
        [
            {"pushed_sha": "f00dfeed"},
            {"sibling_pushed_shas": ("f00dfeed",)},
            {"pushed_sha": "f00dfeed", "status": RunStatus.WAITING_INPUT},
            {"parent": False},
            {"status": RunStatus.FAILED},
            {"status": RunStatus.FAILED, "attempts": MAX_EVENT_ATTEMPTS - 1, "pushed_sha": "f00dfeed"},
            {"status": RunStatus.FAILED, "attempts": MAX_EVENT_ATTEMPTS - 1, "sibling_pushed_shas": ("f00dfeed",)},
            {"status": RunStatus.FAILED, "attempts": MAX_EVENT_ATTEMPTS - 1, "parent": False},
        ],
        ids=[
            "pushed",
            "pushed-to-a-sibling",
            "asked-after-pushing",
            "no-parent",
            "failed",
            "failed-for-good-after-pushing",
            "failed-for-good-after-pushing-to-a-sibling",
            "failed-for-good-without-a-parent",
        ],
    )
    async def test_otherwise_no_parent_hears_of_it(self, drain, fields):
        run = await self._ci_run(**fields)

        await RunEnd(run).aon_run_ended()

        assert not await InboxEvent.objects.filter(kind=EventKind.DELEGATED_CI_OUTCOME).aexists()


class TestMentionReplies:
    @pytest.fixture
    def client(self):
        client = MagicMock()
        with patch("codebase.clients.RepoClient.create_instance", return_value=client):
            yield client

    async def _run(self, status=RunStatus.SUCCESSFUL, summary="Renamed it in the three call sites.") -> Run:
        session = await amake_session()
        return await Run.objects.acreate(
            session=session, trigger_type=SessionOrigin.MR_WEBHOOK, repo_id=session.repo_id, status=status,
            result_summary=summary,
        )  # fmt: skip

    async def _mention(self, run, note_id, *, iid=9, discussion="d", is_diff=False, **fields):
        payload = mention_payload(note_id=note_id) | {"discussion_id": f"{discussion}{note_id}", "is_diff": is_diff}
        return await amake_event(
            await Session.objects.aget(pk=run.session_id), EventKind.MENTION, run=run, state=EventState.TAKEN,
            merge_request_iid=iid, payload=payload, **fields,
        )  # fmt: skip

    async def test_one_mention_gets_the_final_message_in_its_thread(self, drain, client):
        run = await self._run()
        await self._mention(run, 5521, is_diff=True)

        await RunEnd(run).aon_run_ended()

        client.create_merge_request_comment.assert_called_once_with(
            "group/repo", 9, "Renamed it in the three call sites.", reply_to=CommentThread("d5521", on_diff=True)
        )

    async def test_a_question_tells_the_asker_how_to_answer(self, drain, client):
        client.current_user.username = "daiv"
        run = await self._run(status=RunStatus.WAITING_INPUT, summary="Which branch should I target?")
        await self._mention(run, 5521, author_username="alice")

        await RunEnd(run).aon_run_ended()

        body = client.create_merge_request_comment.call_args.args[2]
        assert body.startswith("Which branch should I target?")
        assert body.endswith("@alice, reply mentioning @daiv with your answer.")

    async def test_a_run_that_said_nothing_posts_that_it_could_not_address_the_mention(self, drain, client):
        run = await self._run(summary="")
        await self._mention(run, 5521)

        await RunEnd(run).aon_run_ended()

        assert "An unexpected error occurred" in client.create_merge_request_comment.call_args.args[2]

    async def test_a_mention_no_plugin_hook_could_check_is_asked_for_again(self, drain, client):
        run = await self._run(status=RunStatus.FAILED)
        await Run.objects.filter(pk=run.pk).aupdate(error_message=PROMPT_HOOKS_NEVER_STARTED_MESSAGE)
        event = await self._mention(run, 5521)
        await InboxEvent.objects.filter(pk=event.pk).aupdate(attempts=MAX_EVENT_ATTEMPTS - 1)

        await RunEnd(run).aon_run_ended()

        assert PROMPT_HOOKS_NEVER_STARTED_MESSAGE in client.create_merge_request_comment.call_args.args[2]

    @pytest.mark.parametrize(
        ("attempts", "acted_at", "failure"),
        [(MAX_EVENT_ATTEMPTS - 1, None, EventFailure.RETRIES_EXHAUSTED), (0, timezone.now(), EventFailure.RUN_FAILED)],
        ids=["out-of-attempts", "agent-acted"],
    )
    async def test_a_mention_that_fails_for_good_is_told_in_its_thread(
        self, drain, client, attempts, acted_at, failure
    ):
        run = await self._run(status=RunStatus.FAILED)
        await Run.objects.filter(pk=run.pk).aupdate(agent_acted_at=acted_at)
        event = await self._mention(run, 5521)
        await InboxEvent.objects.filter(pk=event.pk).aupdate(attempts=attempts)

        await RunEnd(run).aon_run_ended()

        stored = await _state(event)
        assert (stored.state, stored.failure, stored.attempts) == (EventState.FAILED, failure, attempts + 1)
        client.create_merge_request_comment.assert_called_once()
        args, kwargs = client.create_merge_request_comment.call_args
        assert (args[:2], kwargs["reply_to"]) == (("group/repo", 9), CommentThread("d5521", on_diff=False))
        assert "An unexpected error occurred" in args[2]

    async def test_several_mentions_get_the_reply_in_the_latest_thread_and_a_link_to_it_in_the_others(
        self, drain, client
    ):
        client.git_platform = GitPlatform.GITLAB
        client.create_merge_request_comment.side_effect = [701, 702, 703]
        run = await self._run()
        await self._mention(run, 1)
        await self._mention(run, 2)
        await self._mention(run, 3, iid=10)

        await RunEnd(run).aon_run_ended()

        calls = [
            (c.args[1], c.args[2], c.kwargs["reply_to"].id) for c in client.create_merge_request_comment.call_args_list
        ]
        assert calls == [
            (9, "Renamed it in the three call sites.", "d2"),
            (9, ANSWERED_IN_ANOTHER_THREAD % {"url": "https://gitlab.example/mr/9#note_701"}, "d1"),
            (10, "Renamed it in the three call sites.", "d3"),
        ]

    @pytest.mark.parametrize(
        ("is_diff", "web_url", "link"),
        [
            (False, "https://github.com/o/r/pull/9#issuecomment-2", "https://github.com/o/r/pull/9#issuecomment-701"),
            (True, "https://github.com/o/r/pull/9#discussion_r2", "https://github.com/o/r/pull/9#discussion_r701"),
        ],
        ids=["conversation", "review-thread"],
    )
    async def test_on_github_the_link_names_the_reply_by_its_kind_of_comment(
        self, drain, client, is_diff, web_url, link
    ):
        client.git_platform = GitPlatform.GITHUB
        client.create_merge_request_comment.side_effect = [701, 702]
        run = await self._run()
        await self._mention(run, 1, is_diff=is_diff)
        latest = await self._mention(run, 2, is_diff=is_diff)
        await InboxEvent.objects.filter(pk=latest.pk).aupdate(payload=latest.payload | {"web_url": web_url})

        await RunEnd(run).aon_run_ended()

        assert client.create_merge_request_comment.call_args.args[2] == ANSWERED_IN_ANOTHER_THREAD % {"url": link}

    async def test_without_the_replys_id_the_link_points_at_the_latest_mention(self, drain, client):
        client.git_platform = GitPlatform.GITLAB
        client.create_merge_request_comment.return_value = None
        run = await self._run()
        await self._mention(run, 1)
        await self._mention(run, 2)

        await RunEnd(run).aon_run_ended()

        body = client.create_merge_request_comment.call_args.args[2]
        assert body == ANSWERED_IN_ANOTHER_THREAD % {"url": "https://gitlab.example/mr/9#2"}

    async def test_a_failed_post_is_logged_and_the_events_stay_handled(self, drain, client, caplog):
        run = await self._run()
        event = await self._mention(run, 5521)
        client.create_merge_request_comment.side_effect = RuntimeError("platform down")

        with caplog.at_level("ERROR", logger="daiv.sessions"):
            await RunEnd(run).aon_run_ended()

        assert "could not reply to the mentions" in caplog.text
        assert caplog.records[-1].exc_info is not None
        assert (await _state(event)).state == EventState.HANDLED

    @pytest.mark.parametrize("status", [RunStatus.FAILED])
    async def test_a_failed_run_replies_nothing(self, drain, client, status):
        run = await self._run(status=status)
        await self._mention(run, 5521)

        await RunEnd(run).aon_run_ended()

        client.create_merge_request_comment.assert_not_called()


class TestSiblingRepository:
    """What a run's end posts on a merge request goes to the repository of the event that asked for it."""

    SIBLING = "group/lib"

    @pytest.fixture
    def client(self):
        client = MagicMock()
        client.current_user.username = "daiv"
        with patch("codebase.clients.RepoClient.create_instance", return_value=client):
            yield client

    async def _run(self, trigger=SessionOrigin.MR_WEBHOOK, status=RunStatus.SUCCESSFUL) -> Run:
        session = await amake_session()
        return await Run.objects.acreate(
            session=session, trigger_type=trigger, repo_id=session.repo_id, status=status, result_summary="Fixed it."
        )

    async def _event(self, run: Run, kind: str, *, repo_id: str, **fields) -> InboxEvent:
        session = await Session.objects.aget(pk=run.session_id)
        return await amake_event(
            session, kind, run=run, state=EventState.TAKEN, merge_request_iid=9, repo_id=repo_id, **fields
        )

    async def test_mentions_of_the_same_iid_in_two_repositories_are_each_answered_in_their_own(self, drain, client):
        run = await self._run()
        payload = mention_payload(note_id=1) | {"discussion_id": "d1"}
        await self._event(run, EventKind.MENTION, repo_id="", payload=payload)
        await self._event(run, EventKind.MENTION, repo_id=self.SIBLING, payload=payload | {"discussion_id": "d2"})

        await RunEnd(run).aon_run_ended()

        replies = [
            (call.args[0], call.args[1], call.kwargs["reply_to"].id)
            for call in client.create_merge_request_comment.call_args_list
        ]
        assert replies == [("group/repo", 9, "d1"), (self.SIBLING, 9, "d2")]

    async def test_an_ownerless_sessions_ci_report_goes_on_the_failing_repositorys_merge_request(self, drain, client):
        run = await self._run(trigger=SessionOrigin.PIPELINE_WEBHOOK)
        await self._event(run, EventKind.CI_FAILED, repo_id=self.SIBLING)

        await RunEnd(run).aon_run_ended()

        client.create_merge_request_comment.assert_called_once_with(self.SIBLING, 9, "Fixed it.")

    async def test_a_failure_no_run_could_examine_leaves_only_its_own_merge_requests_commit_unexamined(self, drain):
        run = await self._run(trigger=SessionOrigin.PIPELINE_WEBHOOK, status=RunStatus.FAILED)
        event = await self._event(run, EventKind.CI_FAILED, repo_id=self.SIBLING, attempts=MAX_EVENT_ATTEMPTS - 1)
        sha = event.payload["sha"]
        main, sibling = [
            await MergeRequestOwnership.objects.acreate(
                repo_id=repo_id,
                merge_request_iid=9,
                session_id=run.session_id,
                source_branch="x",
                last_examined_sha=sha,
            )  # fmt: skip
            for repo_id in ("group/repo", self.SIBLING)
        ]

        await RunEnd(run).aon_run_ended()

        await main.arefresh_from_db()
        await sibling.arefresh_from_db()
        assert (main.last_examined_sha, sibling.last_examined_sha) == (sha, "")


class TestLegFollowUp:
    async def _taken(self, admin_user, status: str, **run_fields) -> tuple[Run, InboxEvent]:
        session = await sync_to_async(make_leg_session)(admin_user)
        run = await sync_to_async(post_leg_follow_up)(session, admin_user)
        await InboxEvent.objects.filter(run=run).aupdate(state=EventState.TAKEN)
        await Run.objects.filter(pk=run.pk).aupdate(status=status, **run_fields)
        return await Run.objects.aget(pk=run.pk), await InboxEvent.objects.aget(run=run)

    async def test_a_run_that_succeeded_handles_it(self, drain, admin_user):
        run, event = await self._taken(admin_user, RunStatus.SUCCESSFUL)

        await RunEnd(run).aon_run_ended()

        assert (await _state(event)).state == EventState.HANDLED

    async def test_a_run_that_failed_fails_it_for_good(self, drain, admin_user):
        run, event = await self._taken(admin_user, RunStatus.FAILED)

        await RunEnd(run).aon_run_ended()

        stored = await _state(event)
        assert (stored.state, stored.failure, stored.attempts) == (EventState.FAILED, EventFailure.RUN_FAILED, 0)
        assert not await Run.objects.filter(session=run.session_id).exclude(status__in=RunStatus.terminal()).aexists()

    async def test_a_run_its_coordinator_stopped_dismisses_it(self, drain, admin_user):
        run, event = await self._taken(admin_user, RunStatus.FAILED, cancel_requested_at=timezone.now())

        await RunEnd(run).aon_run_ended()

        assert (await _state(event)).state == EventState.DISMISSED

    async def test_the_remembered_events_its_failed_run_took_get_another_attempt(self, drain, admin_user):
        run, _ = await self._taken(admin_user, RunStatus.FAILED)
        session = await Session.objects.aget(pk=run.session_id)
        remembered = await amake_event(session, EventKind.CI_PASSED, run=run, state=EventState.TAKEN, wake=False)

        await RunEnd(run).aon_run_ended()

        stored = await _state(remembered)
        assert (stored.state, stored.attempts) == (EventState.PENDING, 1)

    async def test_the_stale_slot_sweep_leaves_it_to_its_runs_end(self, drain, admin_user):
        run, event = await self._taken(admin_user, RunStatus.RUNNING)
        await _stale_slot(run)

        assert await _recover() == 0
        assert (await _state(event)).state == EventState.TAKEN
        await sync_to_async(Run.objects.finish)(run, RunStatus.FAILED, error_message="Dead run")

        stored = await _state(event)
        assert (stored.state, stored.failure, stored.attempts) == (EventState.FAILED, EventFailure.RUN_FAILED, 0)


class TestFollowUpJob:
    """A job sent with ``thread_id``: its caller follows the run that took it, so it ends with that run."""

    async def _taken(self, status: str, **run_fields) -> tuple[Run, InboxEvent, InboxEvent]:
        session = await amake_session()
        run = await Run.objects.acreate(
            session=session, trigger_type=SessionOrigin.API_JOB, repo_id=session.repo_id, status=status, **run_fields
        )
        job = await amake_event(session, EventKind.FOLLOW_UP_JOB, run=run, state=EventState.TAKEN)
        pushed = await amake_event(
            session, EventKind.BRANCH_PUSHED, run=run, state=EventState.TAKEN,
            payload={"before": "a1", "after": "b2", "commit_count": 1, "pusher_username": "sfr"},
        )  # fmt: skip
        return run, job, pushed

    @pytest.mark.parametrize(
        ("error_message", "interrupted", "pushed_attempts"),
        [
            ("GitPushStaleError", False, 1),
            (INTERRUPTED_MESSAGE, True, 0),
            (f"{ENQUEUE_FAILED_PREFIX}: RuntimeError: broker down", False, 1),
        ],
        ids=["failed", "worker-shutdown", "never-handed-to-a-worker"],
    )
    async def test_a_failed_run_fails_it_for_good_and_puts_the_rest_back(
        self, drain, error_message, interrupted, pushed_attempts
    ):
        task_result = await sync_to_async(make_task_result)(status="FAILED") if interrupted else None
        run, job, pushed = await self._taken(RunStatus.FAILED, task_result=task_result, error_message=error_message)

        await RunEnd(run).aon_run_ended()

        stored = await _state(job)
        assert (stored.state, stored.failure, stored.run_id) == (EventState.FAILED, EventFailure.RUN_FAILED, run.pk)
        assert "tried_runs" not in stored.payload
        remembered = await _state(pushed)
        assert (remembered.state, remembered.attempts) == (EventState.PENDING, pushed_attempts)
        assert await sync_to_async(Drain.sessions_to_drain)() == []

    async def test_a_cancelled_run_dismisses_it(self, drain):
        run, job, _ = await self._taken(RunStatus.FAILED, cancel_requested_at=timezone.now())

        await RunEnd(run).aon_run_ended()

        assert (await _state(job)).state == EventState.DISMISSED

    async def test_the_stale_slot_sweep_leaves_it_to_its_runs_end(self, drain):
        run, job, pushed = await self._taken(RunStatus.RUNNING)
        await _stale_slot(run)

        assert await _recover() == 1
        assert ((await _state(job)).state, (await _state(pushed)).state) == (EventState.TAKEN, EventState.PENDING)
        await sync_to_async(Run.objects.finish)(run, RunStatus.FAILED, error_message=DEAD_RUN_MESSAGE)

        stored = await _state(job)
        assert (stored.state, stored.failure) == (EventState.FAILED, EventFailure.RUN_FAILED)


class TestOnceTheAgentActed:
    """A failed run whose agent called a tool was the only attempt at a chat message or a delegation result."""

    async def _run(self, *, acted: bool, status: str = RunStatus.FAILED, **run_fields) -> Run:
        session = await amake_session()
        return await Run.objects.acreate(
            session=session, trigger_type=SessionOrigin.CHAT, repo_id=session.repo_id, status=status,
            agent_acted_at=timezone.now() if acted else None, **run_fields,
        )  # fmt: skip

    async def _taken(self, run: Run, kind: str, **fields) -> InboxEvent:
        session = await Session.objects.aget(pk=run.session_id)
        return await amake_event(session, kind, run=run, state=EventState.TAKEN, **fields)

    async def _states(self, *events: InboxEvent) -> list[tuple[str, str, int]]:
        return [(stored.state, stored.failure, stored.attempts) for stored in [await _state(e) for e in events]]

    @pytest.mark.parametrize("kind", [EventKind.CHAT_MESSAGE, EventKind.DELEGATION_FINISHED])
    async def test_a_failed_run_fails_them_for_good_and_logs(self, drain, caplog, kind):
        run = await self._run(acted=True)
        request = await self._taken(run, kind)

        with caplog.at_level("WARNING", logger="daiv.sessions"):
            await RunEnd(run).aon_run_ended()

        assert await self._states(request) == [(EventState.FAILED, EventFailure.RUN_FAILED, 1)]
        assert await sync_to_async(Drain.sessions_to_drain)() == []
        assert f"failed for good, as the agent of their run acted (run={run.pk} failed): {kind}:" in caplog.text

    async def test_its_ci_failures_and_remembered_events_still_get_another_attempt(self, drain):
        run = await self._run(acted=True)
        ci = await self._taken(run, EventKind.CI_FAILED)
        remembered = await self._taken(run, EventKind.DELEGATION_FINISHED, wake=False)

        await RunEnd(run).aon_run_ended()

        assert await self._states(ci, remembered) == [(EventState.PENDING, "", 1)] * 2

    async def test_a_run_that_failed_before_its_agent_acted_gives_them_another_attempt(self, drain):
        run = await self._run(acted=False)
        chat = await self._taken(run, EventKind.CHAT_MESSAGE)

        await RunEnd(run).aon_run_ended()

        assert await self._states(chat) == [(EventState.PENDING, "", 1)]

    @pytest.mark.parametrize(
        ("acted", "chat_state"),
        [(True, (EventState.FAILED, EventFailure.RUN_FAILED, 0)), (False, (EventState.PENDING, "", 0))],
        ids=["agent-acted", "before-the-agent-acted"],
    )
    async def test_a_run_its_worker_shutdown_interrupted(self, drain, acted, chat_state):
        task_result = await sync_to_async(make_task_result)(status="FAILED")
        run = await self._run(acted=acted, task_result=task_result, error_message=INTERRUPTED_MESSAGE)
        chat = await self._taken(run, EventKind.CHAT_MESSAGE)
        ci = await self._taken(run, EventKind.CI_FAILED)

        await RunEnd(run).aon_run_ended()

        assert await self._states(chat, ci) == [chat_state, (EventState.PENDING, "", 0)]

    async def _stale_run(self, *, acted: bool) -> tuple[Run, InboxEvent, InboxEvent]:
        run = await self._run(acted=acted, status=RunStatus.RUNNING)
        await _stale_slot(run)
        return run, await self._taken(run, EventKind.CHAT_MESSAGE), await self._taken(run, EventKind.CI_FAILED)

    async def test_the_stale_slot_sweep_leaves_them_to_the_end_of_a_run_whose_agent_acted(self, drain):
        run, chat, ci = await self._stale_run(acted=True)

        assert await _recover() == 1
        assert await self._states(chat, ci) == [(EventState.TAKEN, "", 0), (EventState.PENDING, "", 1)]

        await sync_to_async(Run.objects.finish)(run, RunStatus.SUCCESSFUL)
        assert await self._states(chat) == [(EventState.HANDLED, "", 0)]

    async def test_the_stale_slot_sweep_retries_them_when_the_runs_agent_never_acted(self):
        _, chat, ci = await self._stale_run(acted=False)

        assert await _recover() == 2

        assert await self._states(chat, ci) == [(EventState.PENDING, "", 1)] * 2


class TestMergeRequestJob:
    @pytest.fixture
    def client(self):
        client = MagicMock()
        client.current_user.username = "daiv"
        client.git_platform = GitPlatform.GITLAB
        with patch("codebase.clients.RepoClient.create_instance", return_value=client):
            yield client

    async def _taken(self, status: str, summary: str = "", **run_fields) -> tuple[Run, InboxEvent]:
        from tests.unit_tests.sessions.conftest import amake_owned_merge_request
        from tests.unit_tests.sessions.inbox.conftest import post_merge_request_job

        owned = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=7)
        with patch.object(Drain, "start_logged"):
            run = await sync_to_async(post_merge_request_job)(owned)
        await InboxEvent.objects.filter(run=run).aupdate(state=EventState.TAKEN)
        await Run.objects.filter(pk=run.pk).aupdate(status=status, result_summary=summary, **run_fields)
        return await Run.objects.aget(pk=run.pk), await InboxEvent.objects.aget(run=run)

    async def test_its_answer_is_a_new_comment_on_its_merge_request(self, drain, client):
        run, event = await self._taken(RunStatus.SUCCESSFUL, "Code Review #1")

        await RunEnd(run).aon_run_ended()

        client.create_merge_request_comment.assert_called_once_with("group/repo", 7, "Code Review #1")
        assert (await _state(event)).state == EventState.HANDLED

    async def test_its_question_tells_its_requester_how_to_answer(self, drain, client):
        run, _ = await self._taken(RunStatus.WAITING_INPUT, "Which branch should I compare with?")

        await RunEnd(run).aon_run_ended()

        body = client.create_merge_request_comment.call_args.args[2]
        assert body.startswith("Which branch should I compare with?\n\n")
        assert "@pusher" in body

    async def test_a_failed_run_fails_it_for_good_and_says_so_on_the_merge_request(self, drain, client):
        run, event = await self._taken(RunStatus.FAILED)

        await RunEnd(run).aon_run_ended()

        stored = await _state(event)
        assert (stored.state, stored.failure, stored.attempts) == (EventState.FAILED, EventFailure.RUN_FAILED, 0)
        [note] = client.create_merge_request_comment.call_args_list
        assert note.args[:2] == ("group/repo", 7)
        assert "reply_to" not in note.kwargs

    async def test_a_cancelled_run_dismisses_it_and_posts_nothing(self, drain, client):
        run, event = await self._taken(RunStatus.FAILED, cancel_requested_at=timezone.now())

        await RunEnd(run).aon_run_ended()

        assert (await _state(event)).state == EventState.DISMISSED
        client.create_merge_request_comment.assert_not_called()

    async def test_a_run_that_died_with_its_slot_says_so_once_when_it_is_reaped(self, drain, client, caplog):
        run, event = await self._taken(RunStatus.RUNNING)
        await _stale_slot(run)

        assert await _recover() == 0
        assert (await _state(event)).state == EventState.TAKEN
        await sync_to_async(Run.objects.finish)(run, RunStatus.FAILED, error_message=DEAD_RUN_MESSAGE)
        await _recover()

        stored = await _state(event)
        assert (stored.state, stored.failure) == (EventState.FAILED, EventFailure.RUN_FAILED)
        client.create_merge_request_comment.assert_called_once()
        errors = [record for record in caplog.records if record.name == "daiv.sessions" and record.levelname == "ERROR"]
        assert [str(run.pk) in record.getMessage() for record in errors] == [True]


@pytest.mark.usefixtures("portuguese_default")
def test_a_note_posted_once_a_run_ends_is_in_the_instance_default(platform):
    entries = shipped("core")
    client = MagicMock()
    client.git_platform = platform
    noun = "merge request" if platform == GitPlatform.GITLAB else "pull request"

    with patch("codebase.clients.RepoClient.create_instance", return_value=client), catalog(entries, code="pt"):
        MergeRequestReplies.comment_on_merge_requests([("group/repo", 7)], lambda replies: replies.unable_note())

    body = client.create_merge_request_comment.call_args.args[2]
    assert body.startswith(entries[f"An unexpected error occurred while working on this {noun}."])


@pytest.mark.parametrize(
    ("events", "ownerless", "expected"),
    [
        pytest.param([(EventKind.MENTION, True, 7)], False, True, id="mention"),
        pytest.param([(EventKind.MERGE_REQUEST_JOB, True, 7)], False, True, id="merge-request-job"),
        pytest.param([(EventKind.CHAT_MESSAGE, True, None), (EventKind.MENTION, True, 7)], False, True, id="chat-too"),
        pytest.param([(EventKind.CHAT_MESSAGE, True, None)], False, False, id="chat-only"),
        pytest.param([(EventKind.CI_FAILED, True, 7)], True, True, id="ci-failure-without-a-user"),
        pytest.param([(EventKind.CI_FAILED, True, 7)], False, False, id="ci-failure-with-a-user"),
        pytest.param([(EventKind.CI_FAILED, False, 7)], True, False, id="ci-failure-remembered"),
    ],
)
def test_a_run_replies_on_merge_requests_only_for_the_events_whose_settling_posts_its_reply(
    events, ownerless, expected
):
    taken = [InboxEvent(kind=kind, wake=wake, merge_request_iid=iid) for kind, wake, iid in events]

    assert RunEnd.replies_on_merge_requests(taken, ownerless=ownerless) is expected
