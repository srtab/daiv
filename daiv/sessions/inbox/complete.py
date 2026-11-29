"""Settling the events a run took once it ends, then starting the session's next run (research.md R12).

| Run outcome | Its taken events |
|---|---|
| SUCCESSFUL or WAITING_INPUT | ``handled`` |
| FAILED after its owner asked it to stop | ``dismissed``: the owner chose to stop, so they are not retried |
| FAILED after its agent got them (``Run.agent_started_at``) | a waking chat message, mention or delegation result
  (``DELIVERED_ONCE_KINDS``) ``failed`` (``run_failed``): the agent may have acted on it, so a retry could do it twice;
  the others as below |
| FAILED otherwise | back to ``pending`` with ``attempts + 1``, or ``failed`` (``retries_exhausted``) at
  ``MAX_EVENT_ATTEMPTS``, logged with ``logger.error``; a retried CI failure re-examines its merge request as it is
  now |
| FAILED by its worker's shutdown | as any FAILED run, but the events that go back spend no attempt |
| A leg follow-up's run ended, taken or not | ``handled`` when it succeeded, ``dismissed`` when it was cancelled, else
  ``failed`` (``run_failed``), never retried: a second run would start after its batch finished |
| A merge request job's run ended, taken or not | as a leg follow-up's: the job reports that one run |
| A follow-up job's run failed once the drain handed it to a worker, its worker's shutdown included | ``failed``
  (``run_failed``), never retried: its caller follows that run, so a retry would run its prompt again unseen, over the
  edits the failed run may have left in the workspace |

``Run.agent_started_at`` is stamped once the run's setup is done, just before the agent gets its request, and a failed
stamp fails the run there (:mod:`sessions.executor`): a run without it failed in its clone, sandbox, agent build or
hand-off, which changed nothing, and its requests are retried.

A run that still holds its session's slot when it ends frees it: the drain claimed the slot when it created the run,
and only the run's task releases it, so a run stopped or failed before its task ran would keep it. The session is then
drained, except when the run's finish says ``skip_dispatch`` (the drain's own enqueue failed): draining there would
spend every attempt on the enqueue at once, so the sweep retries it instead, a minute apart.

A session with no DAIV user has no one to notify, so a run a CI failure woke posts its outcome on the merge request
instead (FR-018): its final message when it succeeded, its question with how to answer it when it asked one, and, once
CI failures no run could fix fail for good, the fixed note that DAIV could not address them, never the error itself.
A failed post is logged; the events keep their state. When a run a CI failure woke succeeded or asked a question
having pushed nothing, or the CI failure fails for good with none of the runs that tried it having pushed, and its
session was delegated, the parent session remembers it as a ``no_push`` ``delegated_ci_outcome`` (FR-021).

A run that took a merge request job posts its answer as a new comment on the job's merge request when it ended
SUCCESSFUL or WAITING_INPUT; its failure is said there by :mod:`sessions.inbox.merge_request_jobs`.

A run that took mentions and ended SUCCESSFUL or WAITING_INPUT answers them on their merge request (research.md R10):
its final message, its question with how to answer it, or, when it ended with nothing to say, the note that DAIV could
not address them, goes in the latest mention's thread, and each earlier mention's thread gets a line pointing there.
A mention that fails for good, out of attempts or with a run whose agent had it, gets that note in its thread. A failed
post is logged; the events keep their state.

The sweep (``sessions.tasks.drain_inboxes_cron_task``) settles events the same way when their run's slot went stale
before the run ended, reading from the run's row whether its agent got them. A leg follow-up, a merge request job or a
follow-up job waits for its run's end instead, which ``sync_stuck_runs`` writes when the run's worker died.

An inline chat turn takes its events under its holder id until its clone is ready; when the turn ends before that,
:meth:`sessions.inbox.chat_claim.ChatClaim.arelease` puts them back as ``pending`` for the next turn, without spending
an attempt. A turn its owner stopped before DAIV answered is withdrawn (:meth:`RunEnd.awithdraw`): its ``Run`` is
deleted and its events go back the same way.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from urllib.parse import urldefrag

from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone

from asgiref.sync import sync_to_async

from codebase.base import GitPlatform
from core import ui_events
from core.constants import BOT_NAME
from sessions.executor.lock import SessionLock, stale_cutoff
from sessions.inbox.drain import OWN_RUNS, Drain
from sessions.inbox.kinds import DELIVERED_ONCE_KINDS, JOB_KINDS, OWN_RUN_KINDS
from sessions.inbox.post import Inbox
from sessions.live.notify import session_changed
from sessions.models import (
    LINK_FAILED_PREFIX,
    EventFailure,
    EventKind,
    EventState,
    InboxEvent,
    MergeRequestOwnership,
    Run,
    RunStatus,
    Session,
)
from sessions.queue import ENQUEUE_FAILED_PREFIX

if TYPE_CHECKING:
    import uuid
    from collections.abc import Callable, Iterable

    from django.db.models import QuerySet

    from codebase.clients import RepoClient

logger = logging.getLogger("daiv.sessions")

MAX_EVENT_ATTEMPTS = 3
ANSWERED_IN_ANOTHER_THREAD = "I answered this together with a later mention: {url}"


class RunEnd:
    """What ``run``'s end does to its session's inbox."""

    def __init__(self, run: Run):
        self.run = run

    def on_run_ended(self, *, drain: bool = True) -> None:
        """Settle the events the run took, free the slot if the run still holds it, then drain its session unless
        ``drain`` is ``False``. Never raises. SYNC ONLY."""
        run = self.run
        try:
            self.settle_events()
        except Exception:
            logger.exception("inbox: settling the events of run=%s failed; the sweep retries them", run.pk)
        if not run.session_id:
            return
        try:
            SessionLock.release_for_run(run.session_id, run.pk)
        except Exception:
            logger.exception("inbox: could not free the slot run=%s held; it frees once stale", run.pk)
        if drain:
            Drain(run.session_id).start_logged()

    async def aon_run_ended(self, *, drain: bool = True) -> None:
        return await sync_to_async(self.on_run_ended)(drain=drain)

    def withdraw(self) -> None:
        """Delete the chat ``Run`` its owner stopped before DAIV answered, putting back the events it took as
        ``pending`` for the next turn: they never reached the model and cost no attempt. SYNC ONLY."""
        with transaction.atomic():
            InboxEvent.objects.filter(run=self.run, state=EventState.TAKEN).update(
                state=EventState.PENDING, run=None, updated_at=timezone.now()
            )
            Run.objects.filter(pk=self.run.pk).delete()
            transaction.on_commit(ui_events.publisher.runs_changed)

    async def awithdraw(self) -> None:
        return await sync_to_async(self.withdraw)()

    def settle_events(self) -> None:
        """Move the events the run took to the state its outcome calls for, the event it was posted with first, taken
        or not. SYNC ONLY."""
        run = self.run
        for own_runs in OWN_RUNS.values():
            own_runs.end_with_run(run)
        taken = InboxEvent.objects.filter(run=run, state=EventState.TAKEN)
        if run.status in (RunStatus.SUCCESSFUL, RunStatus.WAITING_INPUT):
            woken_by_ci = list(taken.filter(kind=EventKind.CI_FAILED, wake=True, merge_request_iid__isnull=False))
            mentions = list(
                taken.filter(kind=EventKind.MENTION, merge_request_iid__isnull=False).order_by("created_at", "id")
            )
            jobs = list(taken.filter(kind=EventKind.MERGE_REQUEST_JOB))
            if taken.update(state=EventState.HANDLED, updated_at=timezone.now()):
                session_changed(run.session_id)
            if woken_by_ci:
                self._report_to_merge_requests(woken_by_ci)
                self._tell_parent_if_nothing_was_pushed(woken_by_ci)
            if mentions:
                self._reply_to_mentions(mentions)
            if jobs:
                MergeRequestReplies.comment_on_events(
                    jobs, run, lambda replies: replies.answer(run, asker=jobs[0].author_username)
                )
        elif run.status == RunStatus.FAILED and run.cancel_requested_at is not None:
            if taken.update(state=EventState.DISMISSED, updated_at=timezone.now()):
                session_changed(run.session_id)
        elif run.is_interrupted:
            self._fail_follow_up_jobs(taken)
            FailedAttempt(
                taken.exclude(kind__in=OWN_RUN_KINDS), cause=f"run={run.pk} was interrupted", spends_attempt=False
            ).record()
        elif run.status == RunStatus.FAILED:
            # A hand-off the drain failed ran nothing, and ``Drain._undo_take`` puts its events back.
            if not run.error_message.startswith((ENQUEUE_FAILED_PREFIX, LINK_FAILED_PREFIX)):
                self._fail_follow_up_jobs(taken)
            FailedAttempt(taken.exclude(kind__in=OWN_RUN_KINDS), cause=f"run={run.pk} failed").record()

    @classmethod
    def recover_stale_events(cls) -> int:
        """Settle the events taken on sessions whose slot went stale: by their run's outcome when it ended, else as a
        failed attempt, since their run will never end. A job (``JOB_KINDS``) whose run has not ended is left to that
        end, which settles it, and a merge request job's tells its merge request (:mod:`sessions.inbox.own_runs`).
        Returns how many events moved. SYNC ONLY."""
        stale = InboxEvent.objects.filter(state=EventState.TAKEN, session__last_active_at__lt=stale_cutoff())
        moved = 0
        for run in Run.objects.filter(pk__in=stale.filter(run__status__in=RunStatus.terminal()).values("run_id")):
            moved += InboxEvent.objects.filter(run=run, state=EventState.TAKEN).count()
            cls(run).settle_events()
        unended = ~Q(run__status__in=RunStatus.terminal()) & ~Q(kind__in=JOB_KINDS)
        orphaned = stale.filter(Q(run__isnull=True) | unended)
        for thread_id in set(orphaned.values_list("session_id", flat=True)):
            events = orphaned.filter(session_id=thread_id)
            moved += events.count()
            FailedAttempt(events, cause="its run's slot went stale before the run ended").record()
        return moved

    def _fail_follow_up_jobs(self, taken: QuerySet[InboxEvent]) -> None:
        """Fail for good the follow-up jobs among the ``taken`` events of the failed run: their caller follows this
        run, so a retry would run their prompt again unseen, over the edits this run may have left in the workspace."""
        if taken.filter(kind=EventKind.FOLLOW_UP_JOB).update(
            state=EventState.FAILED, failure=EventFailure.RUN_FAILED, updated_at=timezone.now()
        ):
            session_changed(self.run.session_id)

    def _report_to_merge_requests(self, woken_by_ci: list[InboxEvent]) -> None:
        """Post the run's reply (:meth:`MergeRequestReplies.reply`), addressed to no one, on the merge requests whose
        CI failure woke it, when its session has no DAIV user."""
        run = self.run
        if not Session.objects.filter(pk=run.session_id, user__isnull=True).exists() or not run.response_text:
            return
        MergeRequestReplies.comment_on_events(woken_by_ci, run, lambda replies: replies.reply(run, asker=""))

    def _reply_to_mentions(self, mentions: list[InboxEvent]) -> None:
        """Post the run's answer in the thread of the latest mention on each merge request, then in each earlier
        mention's thread a line linking to that answer."""
        from codebase.clients import RepoClient

        run = self.run
        by_merge_request: dict[tuple[str, int], list[InboxEvent]] = {}
        for event in mentions:
            by_merge_request.setdefault((event.effective_repo_id(run.repo_id), event.merge_request_iid), []).append(
                event
            )
        for (repo_id, iid), events in by_merge_request.items():
            *earlier, latest = events
            try:
                replies = MergeRequestReplies(RepoClient.create_instance())
                answer_id = replies.reply_in_thread(repo_id, latest, replies.answer(run, asker=latest.author_username))
                pointer = ANSWERED_IN_ANOTHER_THREAD.format(url=replies.reply_url(latest, answer_id))
                for event in earlier:
                    replies.reply_in_thread(repo_id, event, pointer)
            except Exception:
                logger.exception("inbox: could not reply to the mentions on %s!%s for run=%s", repo_id, iid, run.pk)

    def _tell_parent_if_nothing_was_pushed(self, woken_by_ci: list[InboxEvent]) -> None:
        """Remind the parent of a delegated session of each CI failure that woke the run, when the run pushed
        nothing."""
        run = self.run
        if Run.objects.filter(pk=run.pk).that_pushed().exists():
            return
        session = Session.objects.only("thread_id", "parent_id", "repo_id").get(pk=run.session_id)
        for event in woken_by_ci:
            Inbox.post_no_push(session, event)


class FailedAttempt:
    """A failed attempt at ``events``: each goes back for the next run, or fails once out of attempts. A waking event
    of ``DELIVERED_ONCE_KINDS`` whose run's agent had it fails at once. ``spends_attempt`` is ``False`` for a run its
    worker's shutdown stopped, whose events go back without spending one."""

    def __init__(self, events: Iterable[InboxEvent], *, cause: str, spends_attempt: bool = True):
        self.events = events
        self.cause = cause
        self.spends_attempt = spends_attempt

    def record(self) -> None:
        """Put the events back for the next run, or fail the ones out of attempts or delivered once. SYNC ONLY."""
        events = list(self.events)
        delivered = self._delivered_once(events)
        exhausted: list[InboxEvent] = []
        spent: list[InboxEvent] = []
        for event in events:
            if self.spends_attempt:
                event.attempts += 1
            if event.kind in OWN_RUN_KINDS:
                event.state, event.failure = EventState.FAILED, EventFailure.RUN_FAILED
            elif event.pk in delivered:
                event.state, event.failure = EventState.FAILED, EventFailure.RUN_FAILED
                spent.append(event)
            elif event.attempts >= MAX_EVENT_ATTEMPTS:
                event.state, event.failure = EventState.FAILED, EventFailure.RETRIES_EXHAUSTED
                exhausted.append(event)
            else:
                if self.spends_attempt and event.wake and event.run_id is not None:
                    tried = [*event.payload.get("tried_runs", []), str(event.run_id)]
                    event.payload = {**event.payload, "tried_runs": tried}
                event.state, event.run, event.claim_token = EventState.PENDING, None, ""
            event.save(update_fields=["attempts", "state", "failure", "run", "claim_token", "payload", "updated_at"])
        for thread_id in {event.session_id for event in events}:
            session_changed(thread_id)
        if exhausted:
            logger.error(
                "inbox: %d event(s) of thread_id=%s failed after %d attempts (%s): %s",
                len(exhausted),
                exhausted[0].session_id,
                MAX_EVENT_ATTEMPTS,
                self.cause,
                ", ".join(f"{event.kind}:{event.source_key}" for event in exhausted),
            )
        unfixed = [event for event in exhausted if event.kind == EventKind.CI_FAILED and event.wake]
        on_merge_request = [event for event in unfixed if event.merge_request_iid is not None]
        mentions = [
            event
            for event in [*exhausted, *spent]
            if event.kind == EventKind.MENTION and event.merge_request_iid is not None
        ]
        if not unfixed and not mentions:
            return
        sessions = Session.objects.only("thread_id", "parent_id", "repo_id", "user").in_bulk({
            event.session_id for event in [*unfixed, *mentions]
        })
        self._forget_examined(unfixed, sessions)
        self._note_unfixed_ci_failures(on_merge_request, sessions)
        self._tell_parents_nothing_was_pushed(on_merge_request, sessions)
        self._tell_mentions_they_failed(mentions, sessions)

    @staticmethod
    def _delivered_once(events: list[InboxEvent]) -> set[uuid.UUID]:
        """The waking ``DELIVERED_ONCE_KINDS`` among ``events`` whose run's agent had them (``Run.agent_started_at``),
        read from the database, as a caller's run instance may predate the stamp."""
        candidates = [
            event for event in events if event.wake and event.kind in DELIVERED_ONCE_KINDS and event.run_id is not None
        ]
        if not candidates:
            return set()
        had = set(
            Run.objects.filter(
                pk__in={event.run_id for event in candidates}, agent_started_at__isnull=False
            ).values_list("pk", flat=True)
        )
        return {event.pk for event in candidates if event.run_id in had}

    def _forget_examined(self, failures: list[InboxEvent], sessions: dict[str, Session]) -> None:
        """Leave unexamined the commits of CI failures no run got to examine, so a re-run pipeline on one can wake
        again."""
        for event in failures:
            if (session := sessions.get(event.session_id)) is None:
                continue
            MergeRequestOwnership.objects.filter(
                repo_id=event.effective_repo_id(session.repo_id),
                merge_request_iid=event.merge_request_iid,
                last_examined_sha=event.payload["sha"],
            ).update(last_examined_sha="")

    def _note_unfixed_ci_failures(self, failures: list[InboxEvent], sessions: dict[str, Session]) -> None:
        """Post the note that DAIV could not address them on the merge requests of CI failures no run could fix, when
        their session has no DAIV user."""
        MergeRequestReplies.comment_on_merge_requests(
            {
                (event.effective_repo_id(session.repo_id), event.merge_request_iid)
                for event in failures
                if (session := sessions.get(event.session_id)) is not None and session.user_id is None
            },
            MergeRequestReplies.unable_note,
        )

    def _tell_parents_nothing_was_pushed(self, failures: list[InboxEvent], sessions: dict[str, Session]) -> None:
        """Remind the parent of a delegated session of each CI failure no run could fix and none of the runs that tried
        it pushed for."""
        for event in failures:
            session = sessions.get(event.session_id)
            if session is None or session.parent_id is None:
                continue
            tried = {*event.payload.get("tried_runs", []), *([str(event.run_id)] if event.run_id else [])}
            if not Run.objects.filter(pk__in=tried).that_pushed().exists():
                Inbox.post_no_push(session, event)

    def _tell_mentions_they_failed(self, mentions: list[InboxEvent], sessions: dict[str, Session]) -> None:
        """Post the note that DAIV could not address them in the threads of mentions no run could answer."""
        from codebase.clients import RepoClient

        for event in mentions:
            try:
                replies = MergeRequestReplies(RepoClient.create_instance())
                replies.reply_in_thread(
                    event.effective_repo_id(sessions[event.session_id].repo_id), event, replies.unable_note()
                )
            except Exception:
                logger.exception("inbox: could not tell mention event=%s that it failed", event.pk)


class MergeRequestReplies:
    """What DAIV posts on merge requests through ``client`` once a run ends."""

    def __init__(self, client: RepoClient):
        self.client = client

    @classmethod
    def comment_on_merge_requests(
        cls, merge_requests: Iterable[tuple[str, int]], body: Callable[[MergeRequestReplies], str]
    ) -> None:
        """Post ``body`` on each ``(repo_id, iid)`` merge request; a failed post is logged and the next one is still
        tried."""
        from codebase.clients import RepoClient

        for repo_id, iid in sorted(merge_requests):
            try:
                replies = cls(RepoClient.create_instance())
                replies.client.create_merge_request_comment(repo_id, iid, body(replies))
            except Exception:
                logger.exception("inbox: could not comment on %s!%s", repo_id, iid)

    @classmethod
    def comment_on_events(
        cls, events: Iterable[InboxEvent], run: Run, body: Callable[[MergeRequestReplies], str]
    ) -> None:
        """Post ``body`` on each merge request one of ``events``, of ``run``'s session, names."""
        cls.comment_on_merge_requests(
            {(event.effective_repo_id(run.repo_id), event.merge_request_iid) for event in events}, body
        )

    def reply(self, run: Run, *, asker: str) -> str:
        """``run``'s final message, or its question followed by how ``asker`` answers it: a reply mentioning DAIV. A
        blank ``asker`` leaves the question to whoever reads it."""
        from automation.agent.utils import repo_relative_text

        reply = repo_relative_text(run.response_text)
        if run.status != RunStatus.WAITING_INPUT:
            return reply
        footer = render_to_string(
            "core/ask_user_question.txt", {"asker": asker, "bot_username": self.client.current_user.username}
        )
        return f"{reply.rstrip()}\n\n{footer.strip()}"

    def answer(self, run: Run, *, asker: str) -> str:
        """``run``'s reply to ``asker`` (:meth:`reply`), or, when it said nothing, the note that DAIV could not address
        the request."""
        if not run.response_text:
            return self.unable_note()
        return self.reply(run, asker=asker)

    def unable_note(self, *, failure_message: str | None = None) -> str:
        """The note that DAIV could not address the request; ``failure_message`` replaces its generic first line."""
        return render_to_string(
            "core/unable_address_review.txt",
            {
                "bot_name": BOT_NAME,
                "bot_username": self.client.current_user.username,
                "draft_published": False,
                "failure_message": failure_message,
                "is_gitlab": self.client.git_platform == GitPlatform.GITLAB,
            },
        )

    def reply_in_thread(self, repo_id: str, mention: InboxEvent, body: str) -> str | None:
        """Post ``body`` in ``mention``'s thread; returns the id of the posted comment, when the platform gave one."""
        from codebase.clients.base import CommentThread

        thread = CommentThread(mention.payload["discussion_id"], on_diff=mention.payload.get("is_diff", False))
        return self.client.create_merge_request_comment(repo_id, mention.merge_request_iid, body, reply_to=thread)

    def reply_url(self, mention: InboxEvent, comment_id: str | None) -> str:
        """The web address of the comment ``comment_id`` posted in ``mention``'s thread: the mention's own address with
        the comment's anchor, or the mention's address alone when the platform returned no id."""
        web_url = mention.payload["web_url"]
        if not comment_id:
            return web_url
        if self.client.git_platform == GitPlatform.GITLAB:
            anchor = f"note_{comment_id}"
        elif mention.payload.get("is_diff"):
            anchor = f"discussion_r{comment_id}"
        else:
            anchor = f"issuecomment-{comment_id}"
        return f"{urldefrag(web_url).url}#{anchor}"
