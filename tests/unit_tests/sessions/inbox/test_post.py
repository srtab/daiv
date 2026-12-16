import uuid
from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

import pytest
from sessions.executor.lock import stale_cutoff
from sessions.inbox import kinds
from sessions.inbox.drain import Drain
from sessions.inbox.post import Inbox
from sessions.models import EventKind, EventState, InboxEvent, Run, RunStatus, Session, SessionOrigin

from tests.unit_tests.sessions.inbox.conftest import amake_session, chat_payload, ci_payload, mention_payload

pytestmark = pytest.mark.django_db(transaction=True)


async def _post_ci(thread_id: str, *, pipeline_id: int = 1, wake: bool = True, ref: str = "", **fields):
    return await Inbox(thread_id).apost(
        kind=EventKind.CI_FAILED,
        source_key=kinds.SourceKey.pipeline(pipeline_id),
        payload=ci_payload(pipeline_id),
        wake=wake,
        subject=kinds.Subject.ci(9),
        ref=ref,
        merge_request_iid=9,
        **fields,
    )


class TestIdempotence:
    async def test_the_same_source_twice_inserts_one_event(self, drain):
        session = await amake_session()

        first = await _post_ci(session.thread_id)
        second = await _post_ci(session.thread_id)

        assert first.created is True
        assert second.created is False
        assert second.event.pk == first.event.pk
        assert await InboxEvent.objects.filter(session=session).acount() == 1
        assert [call.args[0].thread_id for call in drain.call_args_list] == [session.thread_id]

    async def test_a_repeat_returns_the_run_the_event_joined(self, drain):
        session = await amake_session(active_run_id="chat-run")

        first = await _post_ci(session.thread_id)
        second = await _post_ci(session.thread_id)

        assert second.run_id == first.run_id is not None


class TestIdleSession:
    async def test_a_waking_event_drains_once_it_commits(self, drain):
        session = await amake_session()

        result = await _post_ci(session.thread_id)

        assert [call.args[0].thread_id for call in drain.call_args_list] == [session.thread_id]
        assert result.event.run_id is None
        assert await Run.objects.filter(session=session).acount() == 0

    async def test_the_run_the_drain_starts_is_returned(self):
        session = await amake_session()
        run = await Run.objects.acreate(
            session=session, trigger_type=SessionOrigin.PIPELINE_WEBHOOK, repo_id=session.repo_id, status="READY"
        )

        def _drain(drain):
            InboxEvent.objects.filter(session_id=drain.thread_id).update(run=run, state=EventState.TAKEN)

        with patch.object(Drain, "start_logged", autospec=True, side_effect=_drain):
            result = await _post_ci(session.thread_id)

        assert result.run_id == run.pk

    async def test_a_stale_holder_does_not_make_the_session_busy(self, drain):
        session = await amake_session(active_run_id="gone", last_active_at=stale_cutoff() - timedelta(minutes=1))

        result = await _post_ci(session.thread_id)

        assert result.run_id is None
        assert await Run.objects.filter(session=session).acount() == 0


class TestBusySession:
    async def test_a_waking_event_creates_the_next_run_for_its_branch(self, drain):
        session = await amake_session(active_run_id="chat-run")

        result = await _post_ci(session.thread_id)

        run = await Run.objects.aget(pk=result.run_id)
        assert run.status == RunStatus.QUEUED
        assert run.trigger_type == SessionOrigin.PIPELINE_WEBHOOK
        assert run.ref == session.ref
        assert run.task_result_id is None
        assert result.event.run_id == run.pk
        assert [call.args[0].thread_id for call in drain.call_args_list] == [session.thread_id]

    async def test_waking_events_on_one_branch_join_the_same_next_run(self, drain):
        session = await amake_session(active_run_id="chat-run")

        first = await _post_ci(session.thread_id, pipeline_id=1)
        chat = await Inbox(session.thread_id).apost(
            kind=EventKind.CHAT_MESSAGE, source_key="chat:m1", payload=chat_payload(), wake=True
        )

        assert chat.run_id == first.run_id
        assert await Run.objects.filter(session=session).acount() == 1

    async def test_the_next_run_shows_what_waits_for_it(self, drain):
        session = await amake_session(active_run_id="chat-run")

        first = await _post_ci(session.thread_id, pipeline_id=1)
        await Inbox(session.thread_id).apost(
            kind=EventKind.CHAT_MESSAGE, source_key="chat:m1", payload=chat_payload("Also add a test"), wake=True
        )

        run = await Run.objects.aget(pk=first.run_id)
        assert run.trigger_type == SessionOrigin.CHAT
        assert run.prompt.startswith("Also add a test\n\nCI failed on this merge request.")

    async def test_events_on_different_branches_get_different_next_runs(self, drain):
        session = await amake_session(active_run_id="chat-run")

        here = await _post_ci(session.thread_id, pipeline_id=1)
        there = await _post_ci(session.thread_id, pipeline_id=2, ref="feat/other")

        assert here.run_id != there.run_id
        assert await Run.objects.filter(pk=there.run_id, ref="feat/other").aexists()

    async def test_a_queued_next_run_is_joined_even_once_the_slot_frees(self, drain):
        session = await amake_session(active_run_id="chat-run")
        first = await _post_ci(session.thread_id, pipeline_id=1)
        await Session.objects.filter(pk=session.pk).aupdate(active_run_id=None)

        second = await _post_ci(session.thread_id, pipeline_id=2)

        assert second.run_id == first.run_id

    async def test_another_requesters_waking_event_gets_its_own_next_run(self, drain, admin_user, member_user):
        session = await amake_session(user=admin_user, active_run_id="chat-run")

        failure = await _post_ci(session.thread_id)
        mention = await Inbox(session.thread_id).apost(
            kind=EventKind.MENTION, source_key="note:1", payload=mention_payload(), wake=True,
            author=member_user,
        )  # fmt: skip

        assert failure.run_id != mention.run_id
        assert await Run.objects.filter(pk=failure.run_id, user=admin_user).aexists()
        assert await Run.objects.filter(pk=mention.run_id, user=member_user).aexists()

    async def test_another_requester_waits_behind_a_queued_next_run_in_one_of_their_own(
        self, drain, admin_user, member_user
    ):
        session = await amake_session(user=admin_user, active_run_id="chat-run")
        failure = await _post_ci(session.thread_id)
        await Session.objects.filter(pk=session.pk).aupdate(active_run_id=None)

        mention = await Inbox(session.thread_id).apost(
            kind=EventKind.MENTION, source_key="note:1", payload=mention_payload(), wake=True,
            author=member_user,
        )  # fmt: skip

        assert None is not mention.run_id != failure.run_id

    async def test_an_unlinked_authors_next_run_records_their_platform_account(self, drain, admin_user):
        session = await amake_session(user=admin_user, active_run_id="chat-run")

        result = await Inbox(session.thread_id).apost(
            kind=EventKind.MENTION, source_key="note:1", payload=mention_payload(), wake=True,
            author_username="stranger", author_provider="gitlab", author_uid="77",
        )  # fmt: skip

        run = await Run.objects.aget(pk=result.run_id)
        assert (run.user_id, run.external_username, run.external_provider, run.external_uid) == (
            None,
            "stranger",
            "gitlab",
            "77",
        )

    async def test_a_person_who_asked_starts_the_next_run(self, drain, member_user):
        session = await amake_session(active_run_id="chat-run")

        result = await Inbox(session.thread_id).apost(
            kind=EventKind.FOLLOW_UP_JOB,
            source_key=kinds.SourceKey.job(uuid.uuid4()),
            payload={"prompt": "Bump it", "trigger_type": SessionOrigin.MCP_JOB},
            wake=True,
            author=member_user,
        )

        run = await Run.objects.aget(pk=result.run_id)
        assert run.trigger_type == SessionOrigin.MCP_JOB
        assert run.user_id == member_user.pk

    async def test_an_older_queued_run_on_the_branch_leaves_the_event_waiting_without_one(self, drain):
        session = await amake_session(active_run_id="chat-run")
        legacy = await Run.objects.acreate(
            session=session, trigger_type=SessionOrigin.API_JOB, repo_id=session.repo_id, ref=session.ref,
            status=RunStatus.QUEUED,
        )  # fmt: skip

        result = await _post_ci(session.thread_id)

        assert (result.created, result.run_id) == (True, None)
        assert result.event.state == EventState.PENDING
        assert [run.pk async for run in Run.objects.filter(session=session)] == [legacy.pk]


class TestAttachNextRun:
    async def test_an_event_left_without_a_run_on_a_busy_session_gets_the_next_run(self, drain):
        session = await amake_session()
        result = await _post_ci(session.thread_id)
        await Session.objects.filter(pk=session.pk).aupdate(active_run_id="chat-run")

        run = await Inbox(result.event.session_id).aattach_next_run(result.event)

        assert (run.status, run.ref) == (RunStatus.QUEUED, session.ref)
        assert (await InboxEvent.objects.aget(pk=result.event.pk)).run_id == run.pk

    async def test_an_idle_session_gets_none(self, drain):
        session = await amake_session()
        result = await _post_ci(session.thread_id)

        assert await Inbox(result.event.session_id).aattach_next_run(result.event) is None

    async def test_an_event_that_joined_a_run_returns_it(self, drain):
        session = await amake_session(active_run_id="chat-run")
        result = await _post_ci(session.thread_id)

        assert (await Inbox(result.event.session_id).aattach_next_run(result.event)).pk == result.run_id


class TestRememberedEvents:
    async def test_a_remembered_event_never_drains_nor_joins_a_run(self, drain):
        session = await amake_session(active_run_id="chat-run")

        result = await Inbox(session.thread_id).apost(
            kind=EventKind.CI_PASSED,
            source_key=kinds.SourceKey.pipeline(3),
            payload=ci_payload(3, status="success"),
            wake=False,
            subject=kinds.Subject.ci(9),
        )

        drain.assert_not_called()
        assert result.run_id is None
        assert result.event.ref == ""

    async def test_a_quiet_ci_failure_records_its_reason(self, drain):
        session = await amake_session()

        result = await _post_ci(session.thread_id, wake=False, reason="already_examined")

        assert result.event.reason == "already_examined"
        drain.assert_not_called()


class TestDelegatedCiOutcome:
    async def _child(self):
        parent = await amake_session(repo_id="group/coordinator")
        return parent, await amake_session(parent=parent)

    async def test_a_retried_pipeline_that_passes_after_another_outcome_still_reaches_the_parent(self, drain):
        """A retried pipeline keeps its id, so only its outcome tells its ending apart from the one before."""
        parent, child = await self._child()

        for outcome in ("no_push", "stopped_after_attempts", "passing"):
            await Inbox.apost_delegated_ci_outcome(
                child,
                repo_id=child.repo_id,
                merge_request_iid=9,
                pipeline_id=830724,
                outcome=outcome,
                web_url="https://ci/830724",
            )

        outcomes = [event.payload["outcome"] async for event in InboxEvent.objects.filter(session=parent)]
        assert sorted(outcomes) == ["no_push", "passing", "stopped_after_attempts"]

    async def test_the_same_outcome_twice_reaches_the_parent_once(self, drain):
        parent, child = await self._child()

        for _ in range(2):
            await Inbox.apost_delegated_ci_outcome(
                child,
                repo_id=child.repo_id,
                merge_request_iid=9,
                pipeline_id=830724,
                outcome="passing",
                web_url="https://ci/830724",
            )

        assert await InboxEvent.objects.filter(session=parent).acount() == 1

    async def test_a_session_without_a_parent_tells_no_one(self, drain):
        session = await amake_session()

        await Inbox.apost_delegated_ci_outcome(
            session,
            repo_id=session.repo_id,
            merge_request_iid=9,
            pipeline_id=1,
            outcome="passing",
            web_url="https://ci/1",
        )

        assert await InboxEvent.objects.acount() == 0


class TestMergeArchivedSession:
    async def _archived_after(self, kind: str, payload: dict, *, by_merge: bool) -> bool:
        session = await amake_session(archived_at=timezone.now(), archived_by_merge=by_merge)
        await Inbox(session.thread_id).apost(kind=kind, source_key="k", payload=payload, wake=True)
        await session.arefresh_from_db()
        return session.archived_at is not None

    @pytest.mark.parametrize("by_merge", [True, False])
    async def test_a_follow_up_job_unarchives_only_one_a_merge_archived(self, drain, by_merge):
        payload = {"prompt": "Bump it", "trigger_type": SessionOrigin.API_JOB}

        assert await self._archived_after(EventKind.FOLLOW_UP_JOB, payload, by_merge=by_merge) is not by_merge

    async def test_another_event_leaves_it_archived(self, drain):
        assert await self._archived_after(EventKind.CI_FAILED, ci_payload(), by_merge=True)


class TestRefusals:
    async def test_an_unknown_session_raises(self, drain):
        with pytest.raises(Session.DoesNotExist):
            await _post_ci(str(uuid.uuid4()))

    async def test_an_invalid_payload_raises(self, drain):
        session = await amake_session()

        with pytest.raises(ValueError, match="missing"):
            await Inbox(session.thread_id).apost(kind=EventKind.CI_FAILED, source_key="k", payload={}, wake=True)

    async def test_a_kind_that_never_wakes_cannot_be_posted_waking(self, drain):
        session = await amake_session()

        with pytest.raises(ValueError, match="never wakes"):
            await Inbox(session.thread_id).apost(
                kind=EventKind.NOTICE, source_key="k", payload={"text": "t"}, wake=True
            )


class TestSiblingRepository:
    async def test_an_event_about_the_sessions_own_repository_names_none(self, drain):
        session = await amake_session()

        result = await _post_ci(session.thread_id, repo_id=session.repo_id)

        assert result.event.repo_id == ""

    async def test_an_event_about_another_repository_keeps_its_branch_and_joins_the_next_run_on_the_sessions(
        self, drain
    ):
        session = await amake_session(ref="chore/x", active_run_id="chat-run")

        result = await _post_ci(session.thread_id, repo_id="group/lib", ref="daiv/lib")

        run = await Run.objects.aget(pk=result.run_id)
        assert (result.event.repo_id, result.event.ref) == ("group/lib", "daiv/lib")
        assert (run.repo_id, run.ref, run.merge_request_iid) == (session.repo_id, "chore/x", None)


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        (EventKind.LEG_FOLLOW_UP, {"prompt": "Make the failing test pass", "batch_id": "b"}),
        (EventKind.MERGE_REQUEST_JOB, {"prompt": "/code-review", "trigger_type": SessionOrigin.API_JOB}),
    ],
)
async def test_a_kind_posted_with_its_own_run_is_refused(kind, payload):
    session = await amake_session()

    with pytest.raises(ValueError, match="posted with its own run"):
        await Inbox(session.thread_id).apost(kind=kind, source_key=f"{kind}:1", payload=payload, wake=True)

    assert not await InboxEvent.objects.filter(session=session).aexists()
