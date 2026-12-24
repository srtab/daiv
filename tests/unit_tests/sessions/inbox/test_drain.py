from datetime import timedelta
from unittest.mock import AsyncMock, Mock, patch

from django.core.cache import cache
from django.utils import timezone

import pytest
from asgiref.sync import sync_to_async
from ninja.testing import TestAsyncClient
from sandbox_envs.models import SandboxEnvironment, Visibility
from sessions.executor.lock import SessionLock, stale_cutoff
from sessions.inbox import kinds
from sessions.inbox.complete import RunEnd
from sessions.inbox.drain import Drain
from sessions.inbox.merge_request_jobs import MergeRequestJobs
from sessions.inbox.ownership import Ownerships
from sessions.inbox.policy import WakePolicy
from sessions.legs import NOT_RUN_ARCHIVED, NOT_RUN_CLOSED, NOT_RUN_MERGED
from sessions.models import (
    EventFailure,
    EventKind,
    EventState,
    InboxEvent,
    MergeRequestOwnership,
    QuietReason,
    ReviewEntry,
    Run,
    RunStatus,
    Session,
    SessionOrigin,
    SessionRepository,
    SessionSubmodule,
)
from sessions.queue import ENQUEUE_FAILED_PREFIX, EnqueueFailure, amark_failed_and_advance
from sessions.review_entries import ReviewEntries

from accounts.models import APIKey, User
from codebase.authorization import RepositoryAccessDenied, assert_can_run
from codebase.models import RepositoryCatalog, ServiceAccountRepository
from daiv.api import api
from tests.unit_tests.sessions.conftest import make_task_result
from tests.unit_tests.sessions.inbox.conftest import (
    amake_event,
    amake_session,
    chat_payload,
    ci_payload,
    make_leg_session,
    mention_payload,
    post_leg_follow_up,
)

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def enqueue():
    with patch("sessions.inbox.drain.aenqueue_run", new=AsyncMock(return_value=None)) as enqueue:
        yield enqueue


async def _state(event: InboxEvent) -> InboxEvent:
    return await InboxEvent.objects.aget(pk=event.pk)


async def _queued_next_run(
    session: Session, *, ref: str | None = None, trigger=SessionOrigin.PIPELINE_WEBHOOK, **fields
) -> Run:
    return await Run.objects.acreate(
        session=session, trigger_type=trigger, repo_id=session.repo_id, ref=session.ref if ref is None else ref,
        status=RunStatus.QUEUED, **fields,
    )  # fmt: skip


async def _failed_enqueue(started: Run, **_kwargs) -> EnqueueFailure:
    await amark_failed_and_advance(
        started, prefix=ENQUEUE_FAILED_PREFIX, err=RuntimeError("x"), log_context="test", skip_dispatch=True
    )
    return EnqueueFailure(task_enqueued=False)


async def _end(run: Run) -> None:
    await Run.objects.filter(pk=run.pk).aupdate(status=RunStatus.SUCCESSFUL)
    await Session.objects.filter(pk=run.session_id).aupdate(active_run_id=None)


class TestSlot:
    async def test_a_live_holder_keeps_the_events_pending(self, enqueue):
        session = await amake_session(active_run_id="chat-run")
        event = await amake_event(session)

        assert await Drain(session.thread_id).astart() is None
        assert (await _state(event)).state == EventState.PENDING
        enqueue.assert_not_awaited()

    async def test_an_archived_session_keeps_its_events_pending_and_out_of_the_sweep(self, enqueue):
        session = await amake_session(archived_at=timezone.now())
        event = await amake_event(session)

        assert await Drain(session.thread_id).astart() is None
        assert (await _state(event)).state == EventState.PENDING
        assert session.thread_id not in await sync_to_async(Drain.sessions_to_drain)()
        enqueue.assert_not_awaited()

    async def test_a_stale_holder_counts_as_free(self, enqueue):
        session = await amake_session(active_run_id="gone", last_active_at=stale_cutoff() - timedelta(minutes=1))
        await amake_event(session)

        run = await Drain(session.thread_id).astart()

        assert run is not None
        assert (await Session.objects.aget(pk=session.pk)).active_run_id == str(run.pk)

    async def test_a_missing_session_starts_nothing(self, enqueue):
        assert await Drain("no-such-thread").astart() is None

    async def test_a_failed_slot_claim_rolls_the_take_back(self, enqueue):
        session = await amake_session()
        event = await amake_event(session)

        with patch.object(SessionLock, "claim_for_run", return_value=False):
            assert await Drain(session.thread_id).astart() is None

        assert not await Run.objects.filter(session=session).aexists()
        stored = await _state(event)
        assert (stored.state, stored.run_id) == (EventState.PENDING, None)
        enqueue.assert_not_awaited()


class TestTaking:
    async def test_the_run_claims_the_slot_and_takes_the_events(self, enqueue):
        session = await amake_session()
        failure = await amake_event(session, merge_request_iid=9)
        note = await amake_event(session, EventKind.NOTICE)

        run = await Drain(session.thread_id).astart()

        assert run.status == RunStatus.READY
        assert run.trigger_type == SessionOrigin.PIPELINE_WEBHOOK
        assert run.ref == session.ref
        assert run.merge_request_iid == 9
        assert "CI failed on this merge request" in run.prompt
        assert (await Session.objects.aget(pk=session.pk)).active_run_id == str(run.pk)
        for event in (failure, note):
            stored = await _state(event)
            assert (stored.state, stored.run_id) == (EventState.TAKEN, run.pk)
        enqueue.assert_awaited_once()
        assert enqueue.await_args.args[0].pk == run.pk

    async def test_the_queued_next_run_is_promoted_with_the_highest_precedence_trigger(self, enqueue):
        session = await amake_session()
        next_run = await _queued_next_run(session)
        await amake_event(session, EventKind.CI_FAILED, run=next_run)
        await amake_event(session, EventKind.MENTION, run=next_run, merge_request_iid=9)

        run = await Drain(session.thread_id).astart()

        assert run.pk == next_run.pk
        stored = await Run.objects.aget(pk=next_run.pk)
        assert stored.status == RunStatus.READY
        assert stored.trigger_type == SessionOrigin.MR_WEBHOOK
        assert await Run.objects.filter(session=session).acount() == 1

    async def test_a_chat_message_gives_the_run_its_message_id_and_override(self, enqueue):
        session = await amake_session()
        payload = {"text": "hi", "agui_message_id": "msg-1", "agent_model": "openrouter:x", "agent_thinking_level": ""}
        await amake_event(session, EventKind.CHAT_MESSAGE, payload=payload)

        run = await Drain(session.thread_id).astart()

        assert (run.trigger_type, run.message_id, run.agent_model) == (SessionOrigin.CHAT, "msg-1", "openrouter:x")

    async def test_older_events_of_a_subject_are_superseded_by_the_newest(self, enqueue):
        session = await amake_session()
        older = await amake_event(session, subject=kinds.Subject.ci(9), payload=ci_payload(1))
        newer = await amake_event(session, subject=kinds.Subject.ci(9), payload=ci_payload(2))

        run = await Drain(session.thread_id).astart()

        assert (await _state(older)).state == EventState.SUPERSEDED
        assert (await _state(older)).run_id == run.pk
        assert (await _state(newer)).state == EventState.TAKEN

    async def test_only_the_first_waking_events_branch_is_taken(self, enqueue):
        session = await amake_session()
        first = await amake_event(session, ref="chore/x")
        other = await amake_event(
            session, EventKind.FOLLOW_UP_JOB, ref="feat/y",
            payload={"prompt": "Bump it", "trigger_type": SessionOrigin.API_JOB, "ref": "feat/y"},
        )  # fmt: skip
        anywhere = await amake_event(session, EventKind.NOTICE, ref="")

        run = await Drain(session.thread_id).astart()

        assert run.ref == "chore/x"
        assert (await _state(first)).state == EventState.TAKEN
        assert (await _state(anywhere)).state == EventState.TAKEN
        assert (await _state(other)).state == EventState.PENDING

    async def test_a_legacy_queued_job_run_is_never_promoted(self, enqueue):
        session = await amake_session()
        legacy = await _queued_next_run(session, trigger=SessionOrigin.API_JOB)
        await amake_event(session)

        run = await Drain(session.thread_id).astart()

        assert run.pk != legacy.pk
        assert (await Run.objects.aget(pk=legacy.pk)).status == RunStatus.QUEUED


async def _chat(session: Session, text: str, **fields) -> InboxEvent:
    return await amake_event(session, EventKind.CHAT_MESSAGE, payload=chat_payload(text), **fields)


async def _drain_and_end(session: Session) -> Run:
    run = await Drain(session.thread_id).astart()
    await _end(run)
    return run


class TestCommands:
    @pytest.mark.parametrize("text", ["/plan the migration", "/no-such-command"], ids=["skill", "unknown"])
    async def test_queued_messages_that_are_not_builtin_commands_still_join(self, enqueue, text):
        session = await amake_session()
        next_run = await _queued_next_run(session, trigger=SessionOrigin.CHAT)
        first = await _chat(session, "Fix the bug", run=next_run)
        second = await _chat(session, text, run=next_run)

        run = await Drain(session.thread_id).astart()

        assert run.pk == next_run.pk
        assert [(await _state(event)).run_id for event in (first, second)] == [run.pk, run.pk]
        assert "Fix the bug" in run.prompt
        assert text in run.prompt

    async def test_a_builtin_command_runs_alone_between_the_messages_around_it(self, enqueue):
        session = await amake_session()
        next_run = await _queued_next_run(session, trigger=SessionOrigin.CHAT)
        events = [
            await _chat(session, "Fix the bug", run=next_run),
            await _chat(session, "/help", run=next_run),
            await _chat(session, "Then add a test", run=next_run),
        ]

        runs = [await _drain_and_end(session) for _ in events]

        assert [run.prompt for run in runs] == ["Fix the bug", "/help", "Then add a test"]
        assert [(await _state(event)).run_id for event in events] == [run.pk for run in runs]
        assert runs[-1].pk == next_run.pk

    async def test_the_next_run_waits_for_the_requests_after_a_command(self, enqueue):
        session = await amake_session()
        next_run = await _queued_next_run(session, trigger=SessionOrigin.CHAT)
        command = await _chat(session, "/agents", run=next_run)
        after = await _chat(session, "Then add a test", run=next_run)

        run = await Drain(session.thread_id).astart()

        assert run.pk != next_run.pk
        assert run.prompt == "/agents"
        assert (await _state(command)).run_id == run.pk
        waiting = await Run.objects.aget(pk=next_run.pk)
        assert (waiting.status, waiting.prompt) == (RunStatus.QUEUED, "Then add a test")
        stored = await _state(after)
        assert (stored.state, stored.run_id) == (EventState.PENDING, next_run.pk)

    @pytest.mark.parametrize(
        ("kind", "payload"),
        [
            (EventKind.CHAT_MESSAGE, chat_payload("  /help")),
            (EventKind.FOLLOW_UP_JOB, {"prompt": "/agents", "trigger_type": SessionOrigin.API_JOB}),
            (EventKind.MENTION, mention_payload("Thanks! @daiv /help")),
        ],
        ids=["chat", "follow-up-job", "mention"],
    )
    async def test_a_command_from_any_person_runs_alone(self, enqueue, admin_user, kind, payload):
        session = await amake_session(user=admin_user)
        command = await amake_event(session, kind, payload=payload, author=admin_user, merge_request_iid=9)
        message = await _chat(session, "Fix the bug", author=admin_user)

        run = await Drain(session.thread_id).astart()

        assert (await _state(command)).run_id == run.pk
        assert (await _state(message)).state == EventState.PENDING

    async def test_a_mention_whose_quoted_body_starts_with_a_command_still_joins(self, enqueue, admin_user):
        session = await amake_session(user=admin_user)
        payload = mention_payload("/help @daiv")
        mention = await amake_event(session, EventKind.MENTION, payload=payload, author=admin_user, merge_request_iid=9)
        message = await _chat(session, "Fix the bug", author=admin_user)

        run = await Drain(session.thread_id).astart()

        assert [(await _state(event)).run_id for event in (mention, message)] == [run.pk, run.pk]

    async def test_a_command_run_takes_no_remembered_event(self, enqueue):
        session = await amake_session()
        await _chat(session, "/help")
        notice = await amake_event(session, EventKind.NOTICE)

        await Drain(session.thread_id).astart()

        stored = await _state(notice)
        assert (stored.state, stored.run_id) == (EventState.PENDING, None)

    async def test_a_requester_is_checked_against_every_repository_of_a_multi_repo_session(self, enqueue, member_user):
        session = await amake_session(user=member_user)
        await SessionRepository.objects.acreate(session=session, position=1, repo_id="acme/mod")
        event = await _chat(session, "Fix the bug", author=member_user)

        denied = Mock(side_effect=RepositoryAccessDenied(["acme/mod"]))
        with patch("sessions.admission.assert_can_run", denied):
            assert await Drain(session.thread_id).astart() is None

        assert list(denied.call_args.args[1]) == [session.repo_id, "acme/mod"]
        assert (await _state(event)).failure == EventFailure.ACCESS_DENIED

    async def test_a_denied_requester_fails_the_requests_on_both_sides_of_a_command(self, enqueue, member_user):
        session = await amake_session(user=member_user)
        next_run = await _queued_next_run(session, trigger=SessionOrigin.CHAT, user=member_user)
        events = [
            await _chat(session, "Fix the bug", author=member_user, run=next_run),
            await _chat(session, "/help", author=member_user, run=next_run),
            await _chat(session, "Then add a test", author=member_user, run=next_run),
        ]

        with patch("sessions.admission.assert_can_run", Mock(side_effect=RepositoryAccessDenied([session.repo_id]))):
            assert await Drain(session.thread_id).astart() is None

        assert {(await _state(event)).state for event in events} == {EventState.FAILED}
        assert (await Run.objects.aget(pk=next_run.pk)).status == RunStatus.FAILED

    async def test_a_ci_failure_taken_after_a_command_is_left_to_a_fix_run(self, enqueue, admin_user):
        session = await amake_session(user=admin_user)
        ownership = await MergeRequestOwnership.objects.acreate(
            repo_id=session.repo_id, merge_request_iid=9, session=session, source_branch=session.ref
        )
        next_run = await _queued_next_run(session, trigger=SessionOrigin.CHAT, user=admin_user)
        await _chat(session, "/help", author=admin_user, run=next_run)
        failure = await amake_event(session, merge_request_iid=9, payload=ci_payload(sha="e96f1f77"), run=next_run)

        command_run = await Drain(session.thread_id).astart()
        await ownership.arefresh_from_db()
        assert (command_run.prompt, ownership.attempts) == ("/help", 0)

        await Run.objects.filter(pk=command_run.pk).aupdate(status=RunStatus.SUCCESSFUL)
        await RunEnd(await Run.objects.aget(pk=command_run.pk)).aon_run_ended()

        stored = await _state(failure)
        assert (stored.state, stored.run_id) == (EventState.TAKEN, next_run.pk)
        assert "CI failed on this merge request" in (await Run.objects.aget(pk=next_run.pk)).prompt
        await ownership.arefresh_from_db()
        assert (ownership.attempts, ownership.last_examined_sha) == (1, "e96f1f77")


class TestNothingToWake:
    async def test_no_waking_event_starts_nothing(self, enqueue):
        session = await amake_session()
        note = await amake_event(session, EventKind.NOTICE)

        assert await Drain(session.thread_id).astart() is None
        assert (await _state(note)).state == EventState.PENDING
        assert (await Session.objects.aget(pk=session.pk)).active_run_id is None

    async def test_a_next_run_left_without_a_waking_event_is_deleted(self, enqueue):
        session = await amake_session()
        next_run = await _queued_next_run(session)
        failure = await amake_event(session, run=next_run, subject=kinds.Subject.ci(9), payload=ci_payload(1))
        passed = await amake_event(session, EventKind.CI_PASSED, run=None, subject=kinds.Subject.ci(9))

        assert await Drain(session.thread_id).astart() is None

        assert not await Run.objects.filter(pk=next_run.pk).aexists()
        assert (await _state(failure)).state == EventState.SUPERSEDED
        assert (await _state(failure)).run_id is None
        assert (await _state(passed)).state == EventState.PENDING

    async def test_a_blocked_delegation_wake_is_only_remembered(self, enqueue):
        session = await amake_session()
        for _ in range(3):
            await Run.objects.acreate(
                session=session, trigger_type=SessionOrigin.PIPELINE_WEBHOOK, repo_id=session.repo_id,
                status=RunStatus.SUCCESSFUL,
            )  # fmt: skip
        finished = await amake_event(session, EventKind.DELEGATION_FINISHED)

        assert await Drain(session.thread_id).astart() is None

        stored = await _state(finished)
        assert (stored.wake, stored.reason, stored.state) == (False, QuietReason.RUN_LIMIT, EventState.PENDING)

    async def test_a_merged_submodule_wakes_past_the_run_limit_as_a_submodule_merge(self, enqueue):
        session = await amake_session()
        for _ in range(3):
            await Run.objects.acreate(
                session=session, trigger_type=SessionOrigin.PIPELINE_WEBHOOK, repo_id=session.repo_id,
                status=RunStatus.SUCCESSFUL,
            )  # fmt: skip
        merged = await amake_event(
            session, EventKind.SUBMODULE_MERGED, repo_id="group/core", ref="", merge_request_iid=12
        )

        run = await Drain(session.thread_id).astart()

        assert (run.trigger_type, run.ref, run.merge_request_iid) == (SessionOrigin.SUBMODULE_MERGE, session.ref, None)
        assert run.prompt.startswith("The merge request `group/core!12` for the submodule `libs/core` was merged")
        assert (await _state(merged)).state == EventState.TAKEN

    async def test_the_run_limit_is_reported_once_the_block_commits(self, enqueue):
        session = await amake_session()
        for _ in range(3):
            await Run.objects.acreate(
                session=session, trigger_type=SessionOrigin.PIPELINE_WEBHOOK, repo_id=session.repo_id,
                status=RunStatus.SUCCESSFUL,
            )  # fmt: skip
        await amake_event(session, EventKind.DELEGATION_FINISHED)

        with patch.object(WakePolicy, "report_run_limit", autospec=True) as report:
            await Drain(session.thread_id).astart()

        assert report.call_args.args[0].session.pk == session.pk


class TestAccess:
    async def test_an_owner_without_access_fails_the_events_and_their_next_run(self, enqueue, member_user):
        session = await amake_session(user=member_user)
        next_run = await _queued_next_run(session, user=member_user)
        event = await amake_event(session, run=next_run)
        denied = Mock(side_effect=RepositoryAccessDenied([session.repo_id]))

        with patch("sessions.admission.assert_can_run", denied):
            assert await Drain(session.thread_id).astart() is None

        denied.assert_called_once_with(member_user, [session.repo_id])
        stored = await _state(event)
        assert (stored.state, stored.failure, stored.run_id) == (EventState.FAILED, EventFailure.ACCESS_DENIED, None)
        failed = await Run.objects.aget(pk=next_run.pk)
        assert (failed.status, failed.error_message) == (RunStatus.FAILED, EventFailure.ACCESS_DENIED.label)
        assert failed.finished_at is not None
        assert (await Session.objects.aget(pk=session.pk)).active_run_id is None
        enqueue.assert_not_awaited()

    async def test_a_follow_up_job_whose_requester_lost_access_still_resolves_as_failed(self, admin_user):
        await cache.aclear()
        _, key = await APIKey.objects.create_key(user=admin_user, name="k")
        client = TestAsyncClient(api, headers={"Authorization": f"Bearer {key}"})
        session = await amake_session(user=admin_user, active_run_id="chat-run", last_active_at=timezone.now())
        body = {"repos": [{"repo_id": session.repo_id, "ref": None}], "prompt": "Bump it"}
        with patch("sessions.queue.run_job_task"):
            submitted = await client.post("/jobs", json=body | {"thread_id": session.thread_id})
        [job] = submitted.json()["jobs"]
        assert job["status"] == "QUEUED"
        await Session.objects.filter(pk=session.pk).aupdate(active_run_id=None)

        with patch("sessions.admission.assert_can_run", Mock(side_effect=RepositoryAccessDenied([session.repo_id]))):
            assert await Drain(session.thread_id).astart() is None

        response = await client.get(f"/jobs/{job['job_id']}")
        assert response.status_code == 200
        assert response.json()["status"] == "FAILED"
        follow_up = await InboxEvent.objects.aget(session=session, kind=EventKind.FOLLOW_UP_JOB)
        assert (follow_up.state, follow_up.failure) == (EventState.FAILED, EventFailure.ACCESS_DENIED)

    async def test_finishing_the_denied_next_run_drains_once_and_leaves_its_events_failed(
        self, enqueue, member_user, admin_user
    ):
        session = await amake_session(user=admin_user)
        next_run = await _queued_next_run(session, trigger=SessionOrigin.API_JOB, user=member_user)
        follow_up = await amake_event(session, EventKind.FOLLOW_UP_JOB, author=member_user, run=next_run)
        failure = await amake_event(session)

        def deny_member(user, repo_ids):
            if user == member_user:
                raise RepositoryAccessDenied(repo_ids)

        with (
            patch("sessions.admission.assert_can_run", Mock(side_effect=deny_member)),
            patch.object(Drain, "start_logged", autospec=True, side_effect=Drain.start_logged) as drained,
        ):
            await Drain(session.thread_id).astart()

        assert [call.args[0].thread_id for call in drained.call_args_list] == [session.thread_id]
        stored = await _state(follow_up)
        assert (stored.state, stored.failure, stored.attempts) == (EventState.FAILED, EventFailure.ACCESS_DENIED, 0)
        assert (await Run.objects.aget(pk=next_run.pk)).status == RunStatus.FAILED
        run = await Run.objects.aget(session=session, status=RunStatus.READY)
        assert (run.user_id, (await _state(failure)).run_id) == (admin_user.pk, run.pk)

    @pytest.mark.parametrize("listed", [False, True])
    async def test_a_service_account_runs_only_on_a_repository_its_list_names(self, enqueue, service_account, listed):
        session = await amake_session(user=service_account)
        await RepositoryCatalog.objects.acreate(
            provider="gitlab",
            slug=session.repo_id,
            name="repo",
            default_branch="main",
            html_url="https://example/repo",
            synced_at=timezone.now(),
        )
        if listed:
            await sync_to_async(ServiceAccountRepository.objects.add)(service_account, session.repo_id)
        next_run = await _queued_next_run(session, user=service_account)
        event = await amake_event(session, run=next_run)

        with (
            patch("sessions.admission.assert_can_run", new=assert_can_run),
            patch("codebase.authorization._enqueue_sync"),
        ):
            await Drain(session.thread_id).astart()

        stored = await _state(event)
        if listed:
            assert (stored.state, stored.run_id) == (EventState.TAKEN, next_run.pk)
            enqueue.assert_awaited_once()
        else:
            assert (stored.state, stored.failure) == (EventState.FAILED, EventFailure.ACCESS_DENIED)
            assert (await Run.objects.aget(pk=next_run.pk)).status == RunStatus.FAILED
            enqueue.assert_not_awaited()

    async def test_an_owner_with_access_starts_the_run(self, enqueue, admin_user):
        session = await amake_session(user=admin_user)
        await amake_event(session)

        run = await Drain(session.thread_id).astart()

        assert run.user_id == admin_user.pk

    async def test_an_ownerless_session_skips_the_check(self, enqueue):
        session = await amake_session(user=None)
        await amake_event(session)

        assert await Drain(session.thread_id).astart() is not None

    async def test_a_mention_is_held_to_no_repository_check(self, enqueue, member_user):
        session = await amake_session(user=None)
        await amake_event(session, EventKind.MENTION, author=member_user)
        denied = Mock(side_effect=RepositoryAccessDenied([session.repo_id]))

        with patch("sessions.admission.assert_can_run", denied):
            run = await Drain(session.thread_id).astart()

        assert run.user_id == member_user.pk
        denied.assert_not_called()

    async def test_a_requester_who_cant_read_a_fetched_submodule_fails_their_events(self, enqueue, member_user):
        session = await amake_session(user=member_user)
        await SessionSubmodule.objects.acreate(
            session=session, root_repo_id=session.repo_id, parent_repo_id=session.repo_id, path="libs/core",
            repo_id="group/core",
        )  # fmt: skip
        event = await amake_event(session)
        readable = Mock(return_value=set())

        with patch("sessions.admission.assert_can_run"), patch("sessions.inbox.drain.viewable_repo_ids", readable):
            assert await Drain(session.thread_id).astart() is None

        readable.assert_called_once_with(member_user, ["group/core"])
        stored = await _state(event)
        assert (stored.state, stored.failure) == (EventState.FAILED, EventFailure.ACCESS_DENIED)
        enqueue.assert_not_awaited()

    async def test_a_requester_who_reads_every_fetched_submodule_starts_the_run(self, enqueue, member_user):
        session = await amake_session(user=member_user)
        await SessionSubmodule.objects.acreate(
            session=session, root_repo_id=session.repo_id, parent_repo_id=session.repo_id, path="libs/core",
            repo_id="group/core",
        )  # fmt: skip
        await amake_event(session)

        with (
            patch("sessions.admission.assert_can_run"),
            patch("sessions.inbox.drain.viewable_repo_ids", Mock(return_value={"group/core"})),
        ):
            assert await Drain(session.thread_id).astart() is not None

    async def test_a_mention_is_held_to_no_submodule_check(self, enqueue, member_user):
        session = await amake_session(user=None)
        await SessionSubmodule.objects.acreate(
            session=session, root_repo_id=session.repo_id, parent_repo_id=session.repo_id, path="libs/core",
            repo_id="group/core",
        )  # fmt: skip
        await amake_event(session, EventKind.MENTION, author=member_user)
        readable = Mock(return_value=set())

        with patch("sessions.inbox.drain.viewable_repo_ids", readable):
            run = await Drain(session.thread_id).astart()

        assert run.user_id == member_user.pk
        readable.assert_not_called()

    async def test_a_denied_requester_fails_only_their_own_requests(self, enqueue, member_user, admin_user):
        session = await amake_session(user=admin_user)
        follow_up = await amake_event(session, EventKind.FOLLOW_UP_JOB, author=member_user)
        failure = await amake_event(session)
        comment = await amake_event(session, EventKind.COMMENT)

        def deny_member(user, repo_ids):
            if user == member_user:
                raise RepositoryAccessDenied(repo_ids)

        with patch("sessions.admission.assert_can_run", Mock(side_effect=deny_member)):
            await Drain(session.thread_id).astart()

        assert (await _state(follow_up)).failure == EventFailure.ACCESS_DENIED
        run = await Run.objects.aget(session=session, status=RunStatus.READY)
        assert run.user_id == admin_user.pk
        assert {(await _state(failure)).run_id, (await _state(comment)).run_id} == {run.pk}


class TestActingUser:
    async def test_the_person_who_woke_the_run_is_whom_it_acts_as(self, enqueue, member_user, admin_user):
        session = await amake_session(user=admin_user)
        await amake_event(session, EventKind.MENTION, author=member_user)

        run = await Drain(session.thread_id).astart()

        assert run.user_id == member_user.pk

    async def test_the_owner_keeps_their_own_environment(self, enqueue, admin_user):
        private = await SandboxEnvironment.objects.acreate(scope=Visibility.USER, user=admin_user, name="mine")
        session = await amake_session(user=admin_user, sandbox_environment=private)
        await amake_event(session, EventKind.CHAT_MESSAGE, author=admin_user)

        run = await Drain(session.thread_id).astart()

        assert run.sandbox_environment_id == private.pk

    async def test_another_persons_request_never_runs_in_the_owners_private_environment(
        self, enqueue, member_user, admin_user
    ):
        await SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).adelete()
        default = await SandboxEnvironment.objects.acreate(scope=Visibility.GLOBAL, name="Default", is_default=True)
        private = await SandboxEnvironment.objects.acreate(scope=Visibility.USER, user=admin_user, name="mine")
        session = await amake_session(user=admin_user, sandbox_environment=private)
        await amake_event(session, EventKind.MENTION, author=member_user)

        run = await Drain(session.thread_id).astart()

        assert run.sandbox_environment_id == default.pk

    async def test_a_follow_up_job_runs_in_the_environment_it_was_submitted_with(self, enqueue, admin_user):
        session = await amake_session(user=admin_user)
        gpu = await SandboxEnvironment.objects.acreate(scope=Visibility.USER, user=admin_user, name="gpu")
        payload = {"prompt": "Train it", "trigger_type": SessionOrigin.API_JOB, "sandbox_environment_id": str(gpu.pk)}
        await amake_event(session, EventKind.FOLLOW_UP_JOB, author=admin_user, payload=payload)

        run = await Drain(session.thread_id).astart()

        assert run.sandbox_environment_id == gpu.pk

    async def test_a_queued_chat_message_gives_the_session_its_tools_selection(self, enqueue, admin_user):
        session = await amake_session(user=admin_user, mcp_overrides={"grafana": "off"})
        payload = chat_payload(mcp_overrides={"grafana": "on"})
        await amake_event(session, EventKind.CHAT_MESSAGE, author=admin_user, payload=payload)

        await Drain(session.thread_id).astart()

        assert (await Session.objects.aget(pk=session.pk)).mcp_overrides == {"grafana": "on"}

    async def test_the_newest_of_each_selection_among_the_queued_messages_wins(self, enqueue, admin_user):
        session = await amake_session(user=admin_user, plugin_overrides={"old": "off"})
        for selection in (
            {"plugin_overrides": {"devkit": "off"}},
            {"plugin_overrides": {}, "mcp_overrides": {"grafana": "on"}},
            {},
        ):
            await amake_event(session, EventKind.CHAT_MESSAGE, author=admin_user, payload=chat_payload(**selection))

        await Drain(session.thread_id).astart()

        stored = await Session.objects.aget(pk=session.pk)
        assert (stored.mcp_overrides, stored.plugin_overrides) == ({"grafana": "on"}, {})

    async def test_a_person_without_an_account_acts_as_no_one(self, enqueue, admin_user):
        session = await amake_session(user=admin_user)
        await amake_event(
            session, EventKind.MENTION, author=None, author_username="stranger", author_provider="gitlab",
            author_uid="77",
        )  # fmt: skip

        run = await Drain(session.thread_id).astart()

        assert (run.user_id, run.external_username, run.external_provider, run.external_uid) == (
            None,
            "stranger",
            "gitlab",
            "77",
        )

    async def test_requests_from_two_people_run_separately_each_as_its_requester(
        self, enqueue, member_user, admin_user
    ):
        session = await amake_session(user=admin_user)
        chat = await amake_event(session, EventKind.CHAT_MESSAGE, author=admin_user)
        mention = await amake_event(session, EventKind.MENTION, author=member_user)

        first = await Drain(session.thread_id).astart()
        await _end(first)
        second = await Drain(session.thread_id).astart()

        assert (first.user_id, (await _state(chat)).run_id) == (admin_user.pk, first.pk)
        assert (second.user_id, (await _state(mention)).run_id) == (member_user.pk, second.pk)

    async def test_a_queued_next_run_keeps_the_requester_it_was_queued_for(self, enqueue, admin_user):
        session = await amake_session(user=admin_user)
        await amake_event(session, EventKind.MENTION, author=None, author_username="stranger")
        job = await _queued_next_run(session, trigger=SessionOrigin.API_JOB, user=admin_user)
        follow_up = await amake_event(session, EventKind.FOLLOW_UP_JOB, author=admin_user, run=job)

        run = await Drain(session.thread_id).astart()

        assert (run.pk != job.pk, run.user_id) == (True, None)
        job = await Run.objects.aget(pk=job.pk)
        assert (job.status, job.user_id) == (RunStatus.QUEUED, admin_user.pk)
        assert ((await _state(follow_up)).state, (await _state(follow_up)).run_id) == (EventState.PENDING, job.pk)

    async def test_a_ci_failure_acts_as_the_owner(self, enqueue, admin_user):
        session = await amake_session(user=admin_user)
        await amake_event(session)

        assert (await Drain(session.thread_id).astart()).user_id == admin_user.pk

    async def test_a_finished_batch_acts_as_its_delegator_with_its_mute(self, enqueue, admin_user):
        session = await amake_session(user=None)
        await amake_event(
            session,
            EventKind.DELEGATION_FINISHED,
            author=admin_user,
            payload={"batch_id": "b", "summary": "s", "muted": True},
        )

        run = await Drain(session.thread_id).astart()

        assert (run.user_id, run.muted) == (admin_user.pk, True)

    async def test_an_ownerless_session_checks_the_user_the_run_acts_as(self, enqueue, member_user):
        session = await amake_session(user=None)
        event = await amake_event(session, EventKind.DELEGATION_FINISHED, author=member_user)
        denied = Mock(side_effect=RepositoryAccessDenied([session.repo_id]))

        with patch("sessions.admission.assert_can_run", denied):
            assert await Drain(session.thread_id).astart() is None

        denied.assert_called_once_with(member_user, [session.repo_id])
        assert (await _state(event)).failure == EventFailure.ACCESS_DENIED


class TestSessionBranch:
    async def test_a_chat_message_follows_the_session_to_the_branch_its_last_run_moved_to(self, enqueue):
        session = await amake_session(ref="chore/x")
        next_run = await _queued_next_run(session, trigger=SessionOrigin.CHAT)
        chat = await amake_event(session, EventKind.CHAT_MESSAGE, run=next_run)
        await Session.objects.filter(pk=session.pk).aupdate(ref="daiv/new-branch")

        run = await Drain(session.thread_id).astart()

        assert (run.pk, run.ref) == (next_run.pk, "daiv/new-branch")
        assert (await _state(chat)).run_id == run.pk

    @pytest.mark.parametrize("branch", ["daiv/new-branch", ""], ids=["published", "merged"])
    async def test_a_follow_up_keeps_its_job_id_when_it_follows_the_session_to_a_new_branch(self, enqueue, branch):
        session = await amake_session(ref="chore/x")
        job = await _queued_next_run(session, trigger=SessionOrigin.API_JOB)
        payload = {"prompt": "Bump it", "trigger_type": SessionOrigin.API_JOB, "ref": ""}
        await amake_event(session, EventKind.FOLLOW_UP_JOB, payload=payload, run=job)
        await Session.objects.filter(pk=session.pk).aupdate(ref=branch)

        run = await Drain(session.thread_id).astart()

        assert (run.pk, run.ref) == (job.pk, branch)

    async def test_a_next_run_another_request_holds_on_its_branch_stays_there(self, enqueue):
        session = await amake_session(ref="chore/x")
        next_run = await _queued_next_run(session, trigger=SessionOrigin.CHAT)
        chat = await amake_event(session, EventKind.CHAT_MESSAGE, run=next_run)
        payload = {"prompt": "Bump it", "trigger_type": SessionOrigin.API_JOB, "ref": "chore/x"}
        pinned = await amake_event(session, EventKind.FOLLOW_UP_JOB, payload=payload, run=next_run)
        await Session.objects.filter(pk=session.pk).aupdate(ref="daiv/new-branch")

        run = await Drain(session.thread_id).astart()

        assert (run.ref, (await _state(chat)).run_id) == ("daiv/new-branch", run.pk)
        assert run.pk != next_run.pk
        assert ((await _state(pinned)).run_id, (await Run.objects.aget(pk=next_run.pk)).ref) == (next_run.pk, "chore/x")

    async def test_a_next_run_whose_place_on_the_new_branch_is_taken_lets_its_requests_go(self, enqueue):
        session = await amake_session(ref="chore/x")
        stale = await _queued_next_run(session, trigger=SessionOrigin.CHAT)
        chat = await amake_event(session, EventKind.CHAT_MESSAGE, run=stale)
        await Session.objects.filter(pk=session.pk).aupdate(ref="daiv/new-branch")
        current = await _queued_next_run(session, ref="daiv/new-branch", trigger=SessionOrigin.CHAT)
        later = await amake_event(session, EventKind.CHAT_MESSAGE, run=current)

        run = await Drain(session.thread_id).astart()

        assert run.pk == current.pk
        assert ((await _state(chat)).run_id, (await _state(later)).run_id) == (current.pk, current.pk)
        assert not await Run.objects.filter(pk=stale.pk).aexists()

    @pytest.mark.parametrize(
        ("kind", "payload"),
        [
            (EventKind.FOLLOW_UP_JOB, {"prompt": "Bump it", "trigger_type": SessionOrigin.API_JOB, "ref": ""}),
            (EventKind.DELEGATION_FINISHED, {"batch_id": "b", "summary": "s"}),
        ],
        ids=["follow-up-without-a-branch", "finished-batch"],
    )
    async def test_a_request_without_a_branch_of_its_own_follows_the_session_too(self, enqueue, kind, payload):
        session = await amake_session(ref="chore/x")
        event = await amake_event(session, kind, payload=payload)
        await Session.objects.filter(pk=session.pk).aupdate(ref="daiv/new-branch")

        run = await Drain(session.thread_id).astart()

        assert (run.ref, (await _state(event)).run_id) == ("daiv/new-branch", run.pk)

    async def test_a_next_run_whose_requests_another_run_took_is_deleted(self, enqueue):
        """A follow-up sent without a branch joins the run of the same person's branch; the next run it waited in would
        otherwise start it again as a plain job."""
        session = await amake_session(ref="")
        on_feat = await _queued_next_run(session, ref="feat", trigger=SessionOrigin.API_JOB)
        blank = await _queued_next_run(session, ref="", trigger=SessionOrigin.API_JOB)
        follow_up = {"prompt": "Bump the version", "trigger_type": SessionOrigin.API_JOB}
        await amake_event(
            session, EventKind.FOLLOW_UP_JOB, ref="feat", run=on_feat, payload=follow_up | {"ref": "feat"}
        )
        await amake_event(session, EventKind.FOLLOW_UP_JOB, ref="", run=blank, payload=follow_up)

        run = await Drain(session.thread_id).astart()

        assert run.pk == on_feat.pk
        assert await InboxEvent.objects.filter(run=on_feat).acount() == 2
        assert not await Run.objects.filter(pk=blank.pk).aexists()

    async def test_a_follow_up_sent_for_a_branch_stays_on_it(self, enqueue):
        session = await amake_session(ref="chore/x")
        payload = {"prompt": "Bump it", "trigger_type": SessionOrigin.API_JOB, "ref": "chore/x"}
        await amake_event(session, EventKind.FOLLOW_UP_JOB, payload=payload)
        await Session.objects.filter(pk=session.pk).aupdate(ref="daiv/new-branch")

        assert (await Drain(session.thread_id).astart()).ref == "chore/x"


class TestQueuedClaims:
    async def test_a_claim_whose_task_waits_for_a_worker_is_kept_alive(self):
        stale = stale_cutoff() - timedelta(minutes=5)
        task_result = await sync_to_async(make_task_result)(status="READY")
        session = await amake_session(last_active_at=stale)
        run = await Run.objects.acreate(
            session=session, trigger_type=SessionOrigin.CHAT, repo_id=session.repo_id, status=RunStatus.READY,
            task_result=task_result,
        )  # fmt: skip
        await Session.objects.filter(pk=session.pk).aupdate(active_run_id=str(run.pk))
        other = await amake_session(active_run_id="chat-run", last_active_at=stale)

        assert await sync_to_async(Drain.keep_queued_claims_alive)() == 1

        assert (await Session.objects.aget(pk=session.pk)).last_active_at > stale_cutoff()
        assert (await Session.objects.aget(pk=other.pk)).last_active_at == stale


class TestEnqueueFailure:
    async def _follow_up_job(self) -> tuple[Session, Run, InboxEvent]:
        session = await amake_session()
        job = await _queued_next_run(session, trigger=SessionOrigin.API_JOB)
        payload = {"prompt": "Bump it", "trigger_type": SessionOrigin.API_JOB, "ref": ""}
        return session, job, await amake_event(session, EventKind.FOLLOW_UP_JOB, payload=payload, run=job)

    async def test_a_follow_up_job_fails_with_the_run_its_caller_follows(self):
        session, job, follow_up = await self._follow_up_job()

        with patch("sessions.inbox.drain.aenqueue_run", new=AsyncMock(side_effect=_failed_enqueue)):
            assert await Drain(session.thread_id).astart() is None

        stored = await _state(follow_up)
        assert (stored.state, stored.failure, stored.run_id) == (EventState.FAILED, EventFailure.RUN_FAILED, job.pk)
        assert (await Session.objects.aget(pk=session.pk)).active_run_id is None

    async def test_a_follow_up_job_whose_runs_finish_did_not_land_stays_with_that_run(self):
        session, job, follow_up = await self._follow_up_job()

        with patch(
            "sessions.inbox.drain.aenqueue_run", new=AsyncMock(return_value=EnqueueFailure(task_enqueued=False))
        ):
            assert await Drain(session.thread_id).astart() is None

        stored = await _state(follow_up)
        assert (stored.state, stored.run_id) == (EventState.TAKEN, job.pk)
        assert (await Session.objects.aget(pk=session.pk)).active_run_id is None

    async def test_it_frees_the_slot_and_puts_the_events_back(self, caplog):
        session = await amake_session()
        event = await amake_event(session)

        with (
            patch("sessions.inbox.drain.aenqueue_run", new=AsyncMock(return_value=EnqueueFailure(task_enqueued=False))),
            caplog.at_level("ERROR", logger="daiv.sessions"),
        ):
            assert await Drain(session.thread_id).astart() is None

        assert (await Session.objects.aget(pk=session.pk)).active_run_id is None
        stored = await _state(event)
        assert (stored.state, stored.run_id) == (EventState.PENDING, None)
        assert "could not enqueue" in caplog.text

    @pytest.mark.parametrize(
        ("before", "after"),
        [((0, ""), (0, "")), ((1, "0ld5ha"), (1, "")), ((2, "e96f1f77"), (2, "e96f1f77"))],
        ids=["first-attempt", "after-an-older-commit", "commit-already-examined"],
    )
    async def test_it_spends_no_ci_attempt(self, before, after):
        session = await amake_session()
        attempts, examined = before
        ownership = await MergeRequestOwnership.objects.acreate(
            repo_id=session.repo_id, merge_request_iid=9, session=session, source_branch=session.ref,
            attempts=attempts, last_examined_sha=examined,
        )  # fmt: skip
        await amake_event(session, merge_request_iid=9, payload=ci_payload(sha="e96f1f77"))

        with patch(
            "sessions.inbox.drain.aenqueue_run", new=AsyncMock(return_value=EnqueueFailure(task_enqueued=False))
        ):
            await Drain(session.thread_id).astart()

        await ownership.arefresh_from_db()
        assert (ownership.attempts, ownership.last_examined_sha) == after

    async def test_a_failure_another_run_took_meanwhile_keeps_its_attempt(self):
        """Once the failed run's end put the failure back, another drain may take it before this one undoes its take;
        that run examines the commit charged here, so the charge stays."""
        session = await amake_session()
        ownership = await MergeRequestOwnership.objects.acreate(
            repo_id=session.repo_id, merge_request_iid=9, session=session, source_branch=session.ref
        )
        failure = await amake_event(session, merge_request_iid=9, payload=ci_payload(sha="e96f1f77"))
        enqueued: list[Run] = []

        async def fail_after_another_drain_took_it(run, **kwargs):
            enqueued.append(run)
            if len(enqueued) > 1:
                return None
            await Run.objects.filter(pk=run.pk).aupdate(status=RunStatus.FAILED)
            await InboxEvent.objects.filter(run=run).aupdate(state=EventState.PENDING, run=None)
            await Session.objects.filter(pk=run.session_id).aupdate(active_run_id=None)
            assert await Drain(session.thread_id).astart() is not None
            return EnqueueFailure(task_enqueued=False)

        with patch("sessions.inbox.drain.aenqueue_run", new=fail_after_another_drain_took_it):
            assert await Drain(session.thread_id).astart() is None

        await ownership.arefresh_from_db()
        assert (ownership.attempts, ownership.last_examined_sha) == (1, "e96f1f77")
        assert (await _state(failure)).run_id == enqueued[1].pk
        assert (await Session.objects.aget(pk=session.pk)).active_run_id == str(enqueued[1].pk)

    async def test_a_crash_after_the_take_leaves_the_attempt_spent(self):
        session = await amake_session()
        ownership = await MergeRequestOwnership.objects.acreate(
            repo_id=session.repo_id, merge_request_iid=9, session=session, source_branch=session.ref, attempts=1
        )
        await amake_event(session, merge_request_iid=9, payload=ci_payload(sha="e96f1f77"))

        with (
            patch("sessions.inbox.drain.aenqueue_run", new=AsyncMock(side_effect=SystemExit)),
            pytest.raises(SystemExit),
        ):
            await Drain(session.thread_id).astart()

        await ownership.arefresh_from_db()
        assert (ownership.attempts, ownership.last_examined_sha) == (2, "e96f1f77")


class TestCiAttempts:
    async def test_taking_a_waking_ci_failure_spends_an_attempt_on_its_commit(self, enqueue):
        session = await amake_session()
        ownership = await MergeRequestOwnership.objects.acreate(
            repo_id=session.repo_id, merge_request_iid=9, session=session, source_branch=session.ref, attempts=1
        )
        await amake_event(session, merge_request_iid=9, payload=ci_payload(sha="e96f1f77"))

        await Drain(session.thread_id).astart()

        await ownership.arefresh_from_db()
        assert (ownership.attempts, ownership.last_examined_sha) == (2, "e96f1f77")

    async def test_a_quiet_ci_failure_spends_nothing(self, enqueue):
        session = await amake_session()
        ownership = await MergeRequestOwnership.objects.acreate(
            repo_id=session.repo_id, merge_request_iid=9, session=session, source_branch=session.ref
        )
        await amake_event(session, EventKind.CHAT_MESSAGE)
        await amake_event(session, merge_request_iid=9, wake=False, reason=QuietReason.ALREADY_EXAMINED)

        await Drain(session.thread_id).astart()

        await ownership.arefresh_from_db()
        assert (ownership.attempts, ownership.last_examined_sha) == (0, "")

    async def test_a_run_that_takes_the_failure_again_after_a_failed_one_spends_nothing_more(self, enqueue):
        session = await amake_session()
        ownership = await MergeRequestOwnership.objects.acreate(
            repo_id=session.repo_id, merge_request_iid=9, session=session, source_branch=session.ref, attempts=2,
            last_examined_sha="e96f1f77",
        )  # fmt: skip
        await amake_event(session, merge_request_iid=9, payload=ci_payload(sha="e96f1f77"), attempts=1)

        assert await Drain(session.thread_id).astart() is not None

        await ownership.arefresh_from_db()
        assert (ownership.attempts, ownership.last_examined_sha) == (2, "e96f1f77")


class TestStoppedWatch:
    @pytest.mark.parametrize(
        "ownership_fields", [{"closed_at": timezone.now()}, {"watch_enabled": False}], ids=["closed", "turned-off"]
    )
    async def test_a_ci_failure_whose_watch_stopped_since_it_was_posted_only_is_remembered(
        self, enqueue, ownership_fields
    ):
        session = await amake_session()
        await MergeRequestOwnership.objects.acreate(
            repo_id=session.repo_id, merge_request_iid=9, session=session, source_branch=session.ref,
            **ownership_fields,
        )  # fmt: skip
        next_run = await _queued_next_run(session)
        failure = await amake_event(session, merge_request_iid=9, run=next_run)

        assert await Drain(session.thread_id).astart() is None

        stored = await _state(failure)
        assert (stored.state, stored.wake, stored.reason) == (EventState.PENDING, False, QuietReason.WATCH_OFF)
        assert not await Run.objects.filter(pk=next_run.pk).aexists()


class TestInactiveServiceAccount:
    @pytest.fixture
    async def session(self, service_account) -> Session:
        return await amake_session(user=service_account)

    @staticmethod
    async def _deactivate(account) -> None:
        await User.objects.filter(pk=account.pk).aupdate(is_active=False)

    async def test_a_ci_failure_posted_before_it_was_deactivated_only_is_remembered(
        self, enqueue, session, service_account
    ):
        next_run = await _queued_next_run(session, user=service_account)
        failure = await amake_event(session, run=next_run)
        await self._deactivate(service_account)

        assert await Drain(session.thread_id).astart() is None

        stored = await _state(failure)
        assert (stored.state, stored.wake, stored.reason) == (EventState.PENDING, False, QuietReason.ACCOUNT_INACTIVE)
        assert not await Run.objects.filter(session=session).aexists()
        enqueue.assert_not_awaited()

    async def test_its_finished_batch_still_resumes_the_run_that_delegated_it(self, enqueue, session, service_account):
        finished = await amake_event(session, EventKind.DELEGATION_FINISHED, author=service_account)
        failure = await amake_event(session)
        await self._deactivate(service_account)

        run = await Drain(session.thread_id).astart()

        assert (run.trigger_type, run.user_id) == (SessionOrigin.DELEGATION_RESUME, service_account.pk)
        assert (await _state(finished)).state == EventState.TAKEN
        assert (await _state(failure)).reason == QuietReason.ACCOUNT_INACTIVE

    async def test_a_job_submitted_before_it_was_deactivated_still_runs(self, enqueue, session, service_account):
        job = await _queued_next_run(session, trigger=SessionOrigin.API_JOB, user=service_account)
        event = await amake_event(session, EventKind.FOLLOW_UP_JOB, run=job, author=service_account)
        await self._deactivate(service_account)

        assert (await Drain(session.thread_id).astart()).pk == job.pk
        assert (await _state(event)).state == EventState.TAKEN


class TestSiblingRepository:
    """Events about a merge request in another repository of a multi-repository session wake the session's own runs,
    on its branch, with that repository checked out beside it."""

    SIBLING = "group/lib"

    async def _owned(self, session: Session, repo_id: str, **fields) -> MergeRequestOwnership:
        branch = "daiv/lib" if repo_id == self.SIBLING else session.ref
        return await MergeRequestOwnership.objects.acreate(
            repo_id=repo_id, merge_request_iid=9, session=session, source_branch=branch, **fields
        )

    async def _failure(self, session: Session, **fields) -> InboxEvent:
        defaults = {"repo_id": self.SIBLING, "ref": "daiv/lib", "merge_request_iid": 9, "subject": "ci:9"}
        return await amake_event(session, **({"payload": ci_payload(sha="e96f1f77")} | defaults | fields))

    async def test_its_ci_failure_wakes_a_run_of_the_session_on_the_sessions_branch(self, enqueue):
        session = await amake_session(ref="chore/x")
        failure = await self._failure(session)

        run = await Drain(session.thread_id).astart()

        assert (run.repo_id, run.ref, run.merge_request_iid) == (session.repo_id, "chore/x", None)
        assert run.trigger_type == SessionOrigin.PIPELINE_WEBHOOK
        assert f"CI failed on the merge request {self.SIBLING}!9." in run.prompt
        stored = await _state(failure)
        assert (stored.state, stored.run_id, stored.ref) == (EventState.TAKEN, run.pk, "daiv/lib")

    async def test_its_failure_spends_its_own_merge_requests_attempt_not_the_main_ones_of_the_same_iid(self, enqueue):
        session = await amake_session()
        main = await self._owned(session, session.repo_id, attempts=1)
        sibling = await self._owned(session, self.SIBLING)
        await self._failure(session)

        await Drain(session.thread_id).astart()

        await main.arefresh_from_db()
        await sibling.arefresh_from_db()
        assert (main.attempts, main.last_examined_sha) == (1, "")
        assert (sibling.attempts, sibling.last_examined_sha) == (1, "e96f1f77")

    async def test_a_failed_enqueue_refunds_its_own_merge_requests_attempt(self):
        session = await amake_session()
        main = await self._owned(session, session.repo_id, attempts=1, last_examined_sha="e96f1f77")
        sibling = await self._owned(session, self.SIBLING)
        await self._failure(session)

        with patch(
            "sessions.inbox.drain.aenqueue_run", new=AsyncMock(return_value=EnqueueFailure(task_enqueued=False))
        ):
            assert await Drain(session.thread_id).astart() is None

        await main.arefresh_from_db()
        await sibling.arefresh_from_db()
        assert (main.attempts, main.last_examined_sha) == (1, "e96f1f77")
        assert (sibling.attempts, sibling.last_examined_sha) == (0, "")

    async def test_it_and_the_main_repositorys_merge_request_of_the_same_iid_do_not_supersede_each_other(self, enqueue):
        session = await amake_session()
        main_failure = await amake_event(session, merge_request_iid=9, subject="ci:9")
        sibling_failure = await self._failure(session)

        run = await Drain(session.thread_id).astart()

        for event in (main_failure, sibling_failure):
            assert ((await _state(event)).state, (await _state(event)).run_id) == (EventState.TAKEN, run.pk)

    async def test_a_newer_result_on_it_supersedes_its_older_failure_and_links_it_to_the_run(self, enqueue):
        session = await amake_session()
        older = await self._failure(session, payload=ci_payload(1))
        newer = await self._failure(session, payload=ci_payload(2))

        run = await Drain(session.thread_id).astart()

        assert ((await _state(older)).state, (await _state(older)).run_id) == (EventState.SUPERSEDED, run.pk)
        assert (await _state(newer)).state == EventState.TAKEN

    async def test_its_event_follows_the_session_to_a_new_branch_and_keeps_its_own(self, enqueue):
        session = await amake_session(ref="chore/x")
        next_run = await _queued_next_run(session)
        failure = await self._failure(session, run=next_run)
        await Session.objects.filter(pk=session.pk).aupdate(ref="daiv/new-branch")

        run = await Drain(session.thread_id).astart()

        assert (run.pk, run.ref) == (next_run.pk, "daiv/new-branch")
        assert ((await _state(failure)).run_id, (await _state(failure)).ref) == (run.pk, "daiv/lib")

    @pytest.mark.parametrize(
        "ownership_fields", [{"closed_at": timezone.now()}, {"watch_enabled": False}], ids=["closed", "turned-off"]
    )
    async def test_its_stopped_watch_quiets_its_failure_and_not_the_main_ones(self, enqueue, ownership_fields):
        session = await amake_session()
        await self._owned(session, session.repo_id)
        await self._owned(session, self.SIBLING, **ownership_fields)
        main_failure = await amake_event(session, merge_request_iid=9, subject="ci:9")
        sibling_failure = await self._failure(session)

        run = await Drain(session.thread_id).astart()

        assert (await _state(main_failure)).run_id == run.pk
        stored = await _state(sibling_failure)
        assert (stored.wake, stored.reason) == (False, QuietReason.WATCH_OFF)


async def _leg_follow_up(user, **fields) -> tuple[Run, InboxEvent]:
    session = await sync_to_async(make_leg_session)(user)
    run = await sync_to_async(post_leg_follow_up)(session, user, **fields)
    return run, await InboxEvent.objects.select_related("session").aget(run=run)


def _after(event: InboxEvent):
    return event.created_at + timedelta(seconds=1)


_PUSH = {"before": "a" * 8, "after": "b" * 8, "commit_count": 1, "pusher_username": "bob"}


class TestLegFollowUp:
    async def test_its_own_run_is_promoted_and_takes_it_alone_with_the_remembered_events(self, enqueue, admin_user):
        run, follow_up = await _leg_follow_up(admin_user, muted=True)
        session = follow_up.session
        push = await amake_event(session, EventKind.BRANCH_PUSHED, payload=_PUSH, ref=session.ref)
        chat = await amake_event(session, EventKind.CHAT_MESSAGE, author=admin_user, created_at=_after(follow_up))
        runs_before = await Run.objects.filter(session=session).acount()

        with patch("sessions.inbox.drain.pinned_agent_override", return_value=("anthropic:claude-sonnet-5-5", "")):
            started = await Drain(session.thread_id).astart()

        assert started.pk == run.pk
        promoted = await Run.objects.aget(pk=run.pk)
        assert (promoted.status, promoted.trigger_type, promoted.batch_id) == (
            RunStatus.READY, SessionOrigin.DELEGATED_JOB, run.batch_id
        )  # fmt: skip
        assert (promoted.ref, promoted.user_id, promoted.muted) == (session.ref, admin_user.pk, True)
        assert (promoted.agent_model, promoted.prompt) == ("anthropic:claude-sonnet-5-5", "Make the failing test pass")
        assert (await Session.objects.aget(pk=session.pk)).active_run_id == str(run.pk)
        assert await Run.objects.filter(session=session).acount() == runs_before
        assert [((await _state(event)).state, (await _state(event)).run_id) for event in (follow_up, push)] == [
            (EventState.TAKEN, run.pk), (EventState.TAKEN, run.pk)
        ]  # fmt: skip
        assert (await _state(chat)).state == EventState.PENDING
        enqueue.assert_awaited_once()

    async def test_a_persons_chat_from_the_same_user_waits_for_a_run_of_its_own(self, enqueue, admin_user):
        run, follow_up = await _leg_follow_up(admin_user)
        session = follow_up.session
        chat = await amake_event(session, EventKind.CHAT_MESSAGE, author=admin_user, created_at=_after(follow_up))

        await Drain(session.thread_id).astart()
        await _end(await Run.objects.aget(pk=run.pk))
        chat_run = await Drain(session.thread_id).astart()

        assert chat_run.pk != run.pk
        assert chat_run.trigger_type == SessionOrigin.CHAT
        assert (await _state(chat)).run_id == chat_run.pk

    async def test_a_requester_who_lost_access_fails_it_and_its_run(self, enqueue, admin_user):
        run, follow_up = await _leg_follow_up(admin_user)

        with (
            patch("sessions.admission.assert_can_run", Mock(side_effect=RepositoryAccessDenied(["acme/api"]))),
            patch("sessions.signals.DelegatedBatch.resume_after") as resumed,
        ):
            assert await Drain(follow_up.session_id).astart() is None

        stored = await _state(follow_up)
        assert (stored.state, stored.failure, stored.run_id) == (EventState.FAILED, EventFailure.ACCESS_DENIED, run.pk)
        failed = await Run.objects.aget(pk=run.pk)
        assert (failed.status, failed.error_message) == (RunStatus.FAILED, EventFailure.ACCESS_DENIED.label)
        assert [call.args[0].pk for call in resumed.call_args_list] == [run.pk]
        enqueue.assert_not_awaited()

    async def test_an_archived_leg_stops_it_so_its_batch_resumes_and_holds_the_rest(self, enqueue, admin_user):
        run, follow_up = await _leg_follow_up(admin_user)
        session = follow_up.session
        ci = await amake_event(session)
        await Session.objects.filter(pk=session.pk).aupdate(archived_at=timezone.now())

        assert session.pk in await sync_to_async(Drain.sessions_to_drain)()
        with patch("sessions.signals.DelegatedBatch.resume_after") as resumed:
            assert await Drain(session.thread_id).astart() is None

        stored = await _state(follow_up)
        assert (stored.state, stored.failure) == (EventState.FAILED, EventFailure.SESSION_ARCHIVED)
        stopped = await Run.objects.aget(pk=run.pk)
        assert (stopped.status, stopped.error_message) == (RunStatus.FAILED, NOT_RUN_ARCHIVED)
        assert [call.args[0].pk for call in resumed.call_args_list] == [run.pk]
        assert (await _state(ci)).state == EventState.PENDING
        assert session.pk not in await sync_to_async(Drain.sessions_to_drain)()
        enqueue.assert_not_awaited()

    async def test_its_references_are_merged_into_the_session(self, enqueue, admin_user):
        reference = {"kind": "issue", "repo_id": "acme/api", "iid": 12}
        _, follow_up = await _leg_follow_up(admin_user, references=[reference])

        await Drain(follow_up.session_id).astart()

        assert reference in (await Session.objects.aget(pk=follow_up.session_id)).external_refs

    @pytest.mark.parametrize(
        ("merged", "failure", "label"),
        [(True, EventFailure.MR_MERGED, NOT_RUN_MERGED), (False, EventFailure.MR_CLOSED, NOT_RUN_CLOSED)],
        ids=["merged", "closed"],
    )
    async def test_a_merge_request_merged_or_closed_since_it_was_sent_stops_it_at_its_start(
        self, enqueue, admin_user, merged, failure, label
    ):
        run, follow_up = await _leg_follow_up(admin_user)
        await Run.objects.filter(session=follow_up.session_id).aupdate(merge_request_iid=4)
        await MergeRequestOwnership.objects.acreate(
            repo_id="acme/api", merge_request_iid=4, session_id=follow_up.session_id, source_branch="daiv/leg-branch"
        )
        await Ownerships("acme/api").aclose(4, merged=merged, by_username="sfr", target_branch="main")

        with patch.object(Drain, "start_logged", autospec=True) as drained:
            assert await Drain(follow_up.session_id).astart() is None

        stored = await _state(follow_up)
        assert (stored.state, stored.failure) == (EventState.FAILED, failure)
        stopped = await Run.objects.aget(pk=run.pk)
        assert (stopped.status, stopped.error_message) == (RunStatus.FAILED, label)
        assert stopped.started_at == stopped.finished_at
        assert follow_up.session_id in [call.args[0].thread_id for call in drained.call_args_list]
        enqueue.assert_not_awaited()

    async def test_a_follow_up_whose_run_already_ended_is_settled_not_started(self, enqueue, admin_user):
        run, follow_up = await _leg_follow_up(admin_user)
        await Run.objects.filter(pk=run.pk).aupdate(status=RunStatus.FAILED, cancel_requested_at=timezone.now())

        with patch.object(Drain, "start_logged", autospec=True):
            assert await Drain(follow_up.session_id).astart() is None

        assert (await _state(follow_up)).state == EventState.DISMISSED
        assert (await Run.objects.aget(pk=run.pk)).status == RunStatus.FAILED
        enqueue.assert_not_awaited()

    async def test_a_follow_up_left_without_its_run_fails_and_the_drain_moves_on(self, enqueue, admin_user):
        _, follow_up = await _leg_follow_up(admin_user)
        await InboxEvent.objects.filter(pk=follow_up.pk).aupdate(run=None)

        with patch.object(Drain, "start_logged", autospec=True):
            assert await Drain(follow_up.session_id).astart() is None

        stored = await _state(follow_up)
        assert (stored.state, stored.failure) == (EventState.FAILED, EventFailure.RUN_FAILED)
        enqueue.assert_not_awaited()

    async def test_a_follow_up_whose_run_succeeded_is_failed_so_the_drain_stops_retaking_it(self, enqueue, admin_user):
        run, follow_up = await _leg_follow_up(admin_user)
        await Run.objects.filter(pk=run.pk).aupdate(status=RunStatus.SUCCESSFUL)

        with patch.object(Drain, "start_logged", autospec=True):
            assert await Drain(follow_up.session_id).astart() is None

        stored = await _state(follow_up)
        assert (stored.state, stored.failure, stored.run_id) == (EventState.FAILED, EventFailure.RUN_FAILED, run.pk)
        enqueue.assert_not_awaited()

    async def test_a_failed_enqueue_ends_it_with_its_run_and_keeps_it_linked(self, admin_user):
        run, follow_up = await _leg_follow_up(admin_user)

        with patch("sessions.inbox.drain.aenqueue_run", new=AsyncMock(side_effect=_failed_enqueue)):
            assert await Drain(follow_up.session_id).astart() is None

        stored = await _state(follow_up)
        assert (stored.state, stored.failure, stored.run_id) == (EventState.FAILED, EventFailure.RUN_FAILED, run.pk)


async def _merge_request_job(**fields) -> tuple[Run, InboxEvent]:
    from tests.unit_tests.sessions.conftest import amake_owned_merge_request
    from tests.unit_tests.sessions.inbox.conftest import post_merge_request_job

    owned = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=7)
    with patch.object(Drain, "start_logged"):
        run = await sync_to_async(post_merge_request_job)(owned, **fields)
    return run, await InboxEvent.objects.select_related("session").aget(run=run)


class TestMergeRequestJob:
    async def test_its_own_run_is_promoted_and_takes_it_alone_with_the_remembered_events(self, enqueue):
        run, job = await _merge_request_job(muted=True, trigger_type=SessionOrigin.MCP_JOB)
        session = job.session
        push = await amake_event(session, EventKind.BRANCH_PUSHED, payload=_PUSH, ref=session.ref)
        mention = await amake_event(
            session, EventKind.MENTION, author_provider="gitlab", author_uid="9", created_at=_after(job)
        )

        started = await Drain(session.thread_id).astart()

        assert started.pk == run.pk
        promoted = await Run.objects.aget(pk=run.pk)
        assert (promoted.status, promoted.trigger_type, promoted.merge_request_iid, promoted.muted) == (
            RunStatus.READY, SessionOrigin.MCP_JOB, 7, True,
        )  # fmt: skip
        assert (promoted.acts_as_user, promoted.runs_alone) == (False, True)
        assert promoted.prompt.startswith("/code-review\n\npusher sent this as a job on !7.")
        assert [(await _state(event)).state for event in (job, push, mention)] == [
            EventState.TAKEN, EventState.TAKEN, EventState.PENDING,
        ]  # fmt: skip
        enqueue.assert_awaited_once()

    @pytest.mark.parametrize(
        ("account", "notifies_question"),
        [({"username": "alice-gl", "provider": "gitlab", "uid": "77"}, False), ({}, True)],
        ids=["platform-account", "no-platform-account"],
    )
    async def test_a_linked_callers_question_notifies_unless_the_merge_request_mentions_them(
        self, enqueue, member_user, account, notifies_question
    ):
        from notifications.choices import EnvelopeStatus
        from notifications.policy import notifies

        account = {"username": "", "provider": "", "uid": ""} | account
        run, job = await _merge_request_job(user=member_user, acts_as_user=True, **account)

        with patch("sessions.admission.assert_can_run"):
            await Drain(job.session_id).astart()

        promoted = await Run.objects.aget(pk=run.pk)
        assert (promoted.status, promoted.user_id) == (RunStatus.READY, member_user.pk)
        assert (promoted.external_username, promoted.external_provider, promoted.external_uid) == (
            account["username"], account["provider"], account["uid"],
        )  # fmt: skip
        assert promoted.external_username == job.author_username
        assert await sync_to_async(notifies)(promoted, EnvelopeStatus.NEEDS_INPUT) is notifies_question

    async def test_a_builtin_command_leaves_the_remembered_events_for_the_next_run(self, enqueue):
        run, job = await _merge_request_job(prompt="/help")
        push = await amake_event(job.session, EventKind.BRANCH_PUSHED, payload=_PUSH, ref=job.session.ref)

        started = await Drain(job.session_id).astart()

        assert started.pk == run.pk
        assert [(await _state(event)).state for event in (job, push)] == [EventState.TAKEN, EventState.PENDING]

    async def test_a_ci_actor_linked_to_a_user_is_checked_against_no_ones_access_and_environments(
        self, enqueue, member_user
    ):
        env = await SandboxEnvironment.objects.acreate(
            scope=Visibility.USER, user=member_user, name="mine", base_image="python:3.14", repo_ids=["group/repo"]
        )
        run, job = await _merge_request_job(user=member_user, username="", provider="", uid="")

        with patch("sessions.admission.assert_can_run", Mock(side_effect=RepositoryAccessDenied(["group/repo"]))):
            started = await Drain(job.session_id).astart()

        assert started.pk == run.pk
        promoted = await Run.objects.aget(pk=run.pk)
        assert (promoted.user_id, promoted.acting_user_id) == (member_user.pk, None)
        assert promoted.sandbox_environment_id != env.pk

    async def test_its_named_environment_reaches_its_run_while_the_session_keeps_its_references_and_tools(
        self, enqueue
    ):
        env = await SandboxEnvironment.objects.acreate(
            scope=Visibility.GLOBAL, name="ci", base_image="python:3.14", repo_ids=["group/repo"]
        )
        run, job = await _merge_request_job(
            references=[{"key": "PROJ-1"}], mcp_switches={"grafana": True}, sandbox_environment_id=str(env.pk)
        )
        await Session.objects.filter(pk=job.session_id).aupdate(mcp_overrides={"mine": "on"})

        await Drain(job.session_id).astart()

        session = await Session.objects.aget(pk=job.session_id)
        assert (session.external_refs, session.mcp_overrides) == ([], {"mine": "on"})
        assert (await Run.objects.aget(pk=run.pk)).sandbox_environment_id == env.pk

    async def test_a_ci_job_on_a_session_of_one_repository_needs_no_access(self, enqueue):
        run, job = await _merge_request_job()

        with patch("sessions.admission.assert_can_run", Mock(side_effect=RepositoryAccessDenied(["group/repo"]))):
            started = await Drain(job.session_id).astart()

        assert started.pk == run.pk

    @pytest.mark.parametrize("linked", [True, False], ids=["user", "account"])
    async def test_a_ci_job_is_refused_on_a_session_whose_other_repositories_it_cant_run_on(
        self, enqueue, member_user, linked
    ):
        person = {"user": member_user, "username": "", "provider": "", "uid": ""} if linked else {}
        run, job = await _merge_request_job(**person)
        await SessionRepository.objects.acreate(session_id=job.session_id, position=1, repo_id="group/private")
        mention = await amake_event(
            job.session, EventKind.MENTION, author_provider="gitlab", author_uid="9", created_at=_after(job)
        )

        denied = Mock(side_effect=RepositoryAccessDenied(["group/private"]))
        with patch("sessions.admission.assert_can_run", denied):
            await Drain(job.session_id).astart()

        stored = await _state(job)
        assert (stored.state, stored.failure, stored.run_id) == (EventState.FAILED, EventFailure.ACCESS_DENIED, run.pk)
        assert (await Run.objects.aget(pk=run.pk)).status == RunStatus.FAILED
        assert (await _state(mention)).state != EventState.FAILED
        if linked:
            denied.assert_called_once_with(member_user, ["group/private"])

    @pytest.mark.parametrize("linked", [True, False], ids=["user", "account"])
    async def test_a_ci_job_is_refused_on_a_session_whose_submodules_it_cant_read(self, enqueue, member_user, linked):
        person = {"user": member_user, "username": "", "provider": "", "uid": ""} if linked else {}
        run, job = await _merge_request_job(**person)
        await SessionSubmodule.objects.acreate(
            session_id=job.session_id, root_repo_id="group/repo", parent_repo_id="group/repo", path="libs/core",
            repo_id="group/core",
        )  # fmt: skip
        readable = Mock(return_value=set())

        with patch("sessions.inbox.drain.viewable_repo_ids", readable):
            await Drain(job.session_id).astart()

        stored = await _state(job)
        assert (stored.state, stored.failure, stored.run_id) == (EventState.FAILED, EventFailure.ACCESS_DENIED, run.pk)
        assert (await Run.objects.aget(pk=run.pk)).status == RunStatus.FAILED
        if linked:
            readable.assert_called_once_with(member_user, ["group/core"])

    async def test_a_ci_job_runs_on_a_session_whose_submodules_its_linked_user_can_read(self, enqueue, member_user):
        run, job = await _merge_request_job(user=member_user, username="", provider="", uid="")
        await SessionSubmodule.objects.acreate(
            session_id=job.session_id, root_repo_id="group/repo", parent_repo_id="group/repo", path="libs/core",
            repo_id="group/core",
        )  # fmt: skip

        with patch("sessions.inbox.drain.viewable_repo_ids", Mock(return_value={"group/core"})):
            started = await Drain(job.session_id).astart()

        assert started.pk == run.pk

    async def test_a_ci_job_runs_on_a_session_whose_other_repositories_its_linked_user_can_run_on(
        self, enqueue, member_user
    ):
        run, job = await _merge_request_job(user=member_user, username="", provider="", uid="")
        await SessionRepository.objects.acreate(session_id=job.session_id, position=1, repo_id="group/other")

        with patch("sessions.admission.assert_can_run") as can_run:
            started = await Drain(job.session_id).astart()

        assert started.pk == run.pk
        can_run.assert_called_once_with(member_user, ["group/other"])
        assert (await Run.objects.aget(pk=run.pk)).acting_user_id is None

    async def test_a_job_acting_as_its_caller_is_checked_against_their_access(
        self, enqueue, mock_repo_client, member_user
    ):
        run, job = await _merge_request_job(user=member_user, acts_as_user=True, username="", provider="", uid="")

        with patch("sessions.admission.assert_can_run", Mock(side_effect=RepositoryAccessDenied(["group/repo"]))):
            assert await Drain(job.session_id).astart() is None
        failed = await Run.objects.aget(pk=run.pk)
        await RunEnd(failed).aon_run_ended(drain=False)

        stored = await _state(job)
        assert (stored.state, stored.failure, stored.run_id) == (EventState.FAILED, EventFailure.ACCESS_DENIED, run.pk)
        note = MergeRequestJobs.not_run[EventFailure.ACCESS_DENIED]
        assert (failed.status, failed.error_message) == (RunStatus.FAILED, note)
        mock_repo_client.create_merge_request_comment.assert_called_once_with("group/repo", 7, note)

    async def test_a_ci_job_attributed_to_a_user_does_not_gate_their_own_older_mention(self, enqueue, member_user):
        run, job = await _merge_request_job(user=member_user, username="", provider="", uid="")
        mention = await amake_event(
            job.session, EventKind.MENTION, author=member_user, created_at=job.created_at - timedelta(minutes=1)
        )

        with patch("sessions.admission.assert_can_run", Mock(side_effect=RepositoryAccessDenied(["group/repo"]))):
            started = await Drain(job.session_id).astart()

        assert (await _state(mention)).run_id == started.pk != run.pk
        assert (await _state(job)).state == EventState.PENDING

    async def test_a_ci_job_attributed_to_a_user_is_not_failed_with_their_own_refused_chat(self, enqueue, member_user):
        run, job = await _merge_request_job(user=member_user, username="", provider="", uid="")
        chat = await amake_event(
            job.session, EventKind.CHAT_MESSAGE, author=member_user, created_at=job.created_at - timedelta(minutes=1)
        )

        with patch("sessions.admission.assert_can_run", Mock(side_effect=RepositoryAccessDenied(["group/repo"]))):
            await Drain(job.session_id).astart()

        assert (await _state(chat)).failure == EventFailure.ACCESS_DENIED
        stored = await _state(job)
        assert (stored.state, stored.run_id) == (EventState.TAKEN, run.pk)

    @pytest.mark.parametrize(("merged", "failure"), [(True, EventFailure.MR_MERGED), (False, EventFailure.MR_CLOSED)])
    async def test_a_merge_request_that_ended_meanwhile_stops_it_and_says_so(
        self, enqueue, mock_repo_client, merged, failure
    ):
        run, job = await _merge_request_job()
        await MergeRequestOwnership.objects.filter(repo_id="group/repo", merge_request_iid=7).aupdate(
            merged=merged, closed_at=timezone.now()
        )

        assert await Drain(job.session_id).astart() is None

        stored = await _state(job)
        assert (stored.state, stored.failure) == (EventState.FAILED, failure)
        stopped = await Run.objects.aget(pk=run.pk)
        assert stopped.status == RunStatus.FAILED
        mock_repo_client.create_merge_request_comment.assert_called_once_with("group/repo", 7, stopped.error_message)
        assert "before the job could start" in stopped.error_message
        enqueue.assert_not_awaited()

    async def test_an_archived_session_stops_it_and_posts_nothing(self, enqueue, mock_repo_client):
        run, job = await _merge_request_job()
        await Session.objects.filter(pk=job.session_id).aupdate(archived_at=timezone.now())

        assert job.session_id in await sync_to_async(Drain.sessions_to_drain)()
        assert await Drain(job.session_id).astart() is None

        stored = await _state(job)
        assert (stored.state, stored.failure) == (EventState.FAILED, EventFailure.SESSION_ARCHIVED)
        stopped = await Run.objects.aget(pk=run.pk)
        assert (stopped.status, stopped.error_message) == (RunStatus.FAILED, NOT_RUN_ARCHIVED)
        mock_repo_client.create_merge_request_comment.assert_not_called()
        enqueue.assert_not_awaited()

    async def test_posting_on_an_idle_session_starts_it_at_once(self, enqueue):
        from tests.unit_tests.sessions.conftest import amake_owned_merge_request
        from tests.unit_tests.sessions.inbox.conftest import post_merge_request_job

        owned = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=7)

        run = await sync_to_async(post_merge_request_job)(owned)

        assert run.status == RunStatus.READY
        enqueue.assert_awaited_once()

    async def test_posting_on_a_busy_session_leaves_it_queued_until_the_slot_frees(self, enqueue):
        from tests.unit_tests.sessions.conftest import amake_owned_merge_request
        from tests.unit_tests.sessions.inbox.conftest import post_merge_request_job

        owned = await amake_owned_merge_request(repo_id="group/repo", merge_request_iid=7)
        await Session.objects.filter(pk=owned.session_id).aupdate(active_run_id="other", last_active_at=timezone.now())

        run = await sync_to_async(post_merge_request_job)(owned)

        assert run.status == RunStatus.QUEUED
        await Session.objects.filter(pk=owned.session_id).aupdate(active_run_id=None)
        assert (await Drain(owned.session_id).astart()).pk == run.pk


class TestAcceptingAReview:
    async def test_a_run_taking_a_code_review_mention_reviews_its_merge_request_once_it_starts(
        self, enqueue, admin_user
    ):
        session = await amake_session(user=admin_user)
        payload = mention_payload("@daiv /code-review")
        await amake_event(session, EventKind.MENTION, payload=payload, author=admin_user, merge_request_iid=9)

        with patch.object(ReviewEntries, "sync_on_commit") as sync:
            run = await Drain(session.thread_id).astart()

        entry = await ReviewEntry.objects.aget(run=run)
        assert (entry.repo_id, entry.merge_request_iid, entry.sha) == (session.repo_id, 9, "")
        sync.assert_not_called()

    async def test_one_batched_with_other_requests_still_makes_its_run_a_review(self, enqueue, admin_user):
        session = await amake_session(user=admin_user)
        await _chat(session, "Fix the bug", author=admin_user)
        payload = mention_payload("@daiv /code-review")
        await amake_event(session, EventKind.MENTION, payload=payload, author=admin_user, merge_request_iid=9)

        run = await Drain(session.thread_id).astart()

        assert await InboxEvent.objects.filter(run=run).acount() == 2
        assert await ReviewEntry.objects.filter(run=run).acount() == 1

    async def test_a_jobs_run_keeps_the_one_review_its_post_accepted(self, enqueue):
        with patch.object(ReviewEntries, "sync_on_commit"):
            run, job = await _merge_request_job()

        await Drain(job.session.thread_id).astart()

        assert await ReviewEntry.objects.filter(run=run).acount() == 1

    async def test_a_run_taking_the_answer_to_a_reviews_question_reviews_again(self, enqueue, admin_user):
        session = await amake_session(user=admin_user)
        asked = await Run.objects.acreate(
            session=session,
            trigger_type=SessionOrigin.API_JOB,
            repo_id=session.repo_id,
            status=RunStatus.WAITING_INPUT,
            finished_at=timezone.now(),
        )
        await ReviewEntry.objects.acreate(run=asked, repo_id=session.repo_id, merge_request_iid=9, sha="abc")
        await amake_event(session, EventKind.MENTION, author=admin_user, merge_request_iid=9)

        run = await Drain(session.thread_id).astart()

        entry = await ReviewEntry.objects.aget(run=run)
        assert (entry.merge_request_iid, entry.sha) == (9, "")

    async def test_other_requests_are_no_review(self, enqueue, admin_user):
        session = await amake_session(user=admin_user)
        await amake_event(session, EventKind.MENTION, author=admin_user, merge_request_iid=9)

        await Drain(session.thread_id).astart()

        assert not await ReviewEntry.objects.aexists()
