"""Settling the events a run took once it ends, then starting the session's next run (research.md R12).

| Run outcome | Its taken events |
|---|---|
| SUCCESSFUL or WAITING_INPUT | ``handled`` |
| FAILED after its owner asked it to stop | ``dismissed``: the owner chose to stop, so they are not retried |
| FAILED after its agent acted (``Run.agent_acted_at``) | a waking chat message, mention or delegation result
  (``DELIVERED_ONCE_KINDS``) ``failed`` (``run_failed``), logged with ``logger.warning``: the agent may have acted on
  it, so a retry could do it twice; the others as below |
| FAILED otherwise | back to ``pending`` with ``attempts + 1``, or ``failed`` (``retries_exhausted``) at
  ``MAX_EVENT_ATTEMPTS``, logged with ``logger.error``; a retried CI failure re-examines its merge request as it is
  now |
| FAILED by its worker's shutdown | as any FAILED run, but the events that go back spend no attempt |
| A leg follow-up's run ended, taken or not | ``handled`` when it succeeded, ``dismissed`` when it was cancelled, else
  ``failed`` (``run_failed``), never retried: a second run would start after its batch finished |
| A merge request job's run ended, taken or not | as a leg follow-up's: the job reports that one run |
| A follow-up job's run failed, its hand-off to a worker and its worker's shutdown included | ``failed``
  (``run_failed``), never retried: its caller follows that run, so a retry would run its prompt again unseen, over the
  edits the failed run may have left in the workspace |

``Run.agent_acted_at`` is stamped when the agent first calls a tool, before the tool runs
(:mod:`sessions.executor.acted`): a run without it failed before the agent changed anything (in its clone, sandbox,
agent build, hand-off or a model call that never answered), and its requests are retried.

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
A mention that fails for good, out of attempts or with a run whose agent acted, gets that note in its thread. A failed
post is logged; the events keep their state.

The sweep (``sessions.tasks.drain_inboxes_cron_task``) settles events the same way when their run's slot went stale
before the run ended. A leg follow-up, a merge request job or a follow-up job waits for its run's end instead, which
``sync_stuck_runs`` writes when the run's worker died, and so does a waking chat message, mention or delegation result
whose run's agent acted, since that end decides whether it was answered.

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
from django.db.models import BooleanField, ExpressionWrapper, Q
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop

from asgiref.sync import sync_to_async

from codebase.base import GitPlatform
from core import ui_events
from core.constants import BOT_NAME, PROMPT_HOOKS_NEVER_STARTED_MESSAGE
from core.site_settings import site_settings
from sessions.executor.lock import SessionLock, stale_cutoff
from sessions.inbox.drain import OWN_RUNS, Drain
from sessions.inbox.kinds import DELIVERED_ONCE_KINDS, JOB_KINDS, OWN_RUN_KINDS
from sessions.inbox.post import Inbox
from sessions.live.notify import session_changed
from sessions.models import (
    EventFailure,
    EventKind,
    EventState,
    InboxEvent,
    MergeRequestOwnership,
    Run,
    RunStatus,
    Session,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from django.db.models import QuerySet

    from codebase.clients import RepoClient

logger = logging.getLogger("daiv.sessions")

MAX_EVENT_ATTEMPTS = 3
_ACTED_ON = Q(wake=True, kind__in=DELIVERED_ONCE_KINDS, run__agent_acted_at__isnull=False)
ANSWERED_IN_ANOTHER_THREAD = gettext_noop("I answered this together with a later mention: %(url)s")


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

    @staticmethod
    def replies_on_merge_requests(events: Iterable[InboxEvent], *, ownerless: bool) -> bool:
        """Whether a run that took ``events`` posts its reply on a merge request once it ends (:meth:`settle_events`):
        it took a mention or a merge request job, or, in a session with no DAIV user (``ownerless``), a CI failure
        that woke it."""
        return any(
            event.merge_request_iid is not None
            and (
                event.kind in (EventKind.MENTION, EventKind.MERGE_REQUEST_JOB)
                or (ownerless and event.kind == EventKind.CI_FAILED and event.wake)
            )
            for event in events
        )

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
        elif run.status == RunStatus.FAILED:
            interrupted = run.is_interrupted
            FailedAttempt(
                taken.exclude(kind__in=OWN_RUN_KINDS),
                cause=f"run={run.pk} {'was interrupted' if interrupted else 'failed'}",
                spends_attempt=not interrupted,
            ).record()

    @classmethod
    def recover_stale_events(cls) -> int:
        """Settle the events taken on sessions whose slot went stale: by their run's outcome when it ended, else as a
        failed attempt, since their run will never end. A job (``JOB_KINDS``) whose run has not ended is left to that
        end, which settles it, and a merge request job's tells its merge request (:mod:`sessions.inbox.own_runs`). So
        is a waking event of ``DELIVERED_ONCE_KINDS`` whose run's agent acted, as that end says whether it was answered.
        Returns how many events moved. SYNC ONLY."""
        stale = InboxEvent.objects.filter(state=EventState.TAKEN, session__last_active_at__lt=stale_cutoff())
        moved = 0
        for run in Run.objects.filter(pk__in=stale.filter(run__status__in=RunStatus.terminal()).values("run_id")):
            moved += InboxEvent.objects.filter(run=run, state=EventState.TAKEN).count()
            cls(run).settle_events()
        unended = ~Q(run__status__in=RunStatus.terminal()) & ~Q(kind__in=JOB_KINDS) & ~_ACTED_ON
        orphaned = stale.filter(Q(run__isnull=True) | unended)
        for thread_id in set(orphaned.values_list("session_id", flat=True)):
            events = orphaned.filter(session_id=thread_id)
            moved += events.count()
            FailedAttempt(events, cause="its run's slot went stale before the run ended").record()
        return moved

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
            iid = event.merge_request_iid
            if iid is None:  # a mention always names a merge request; settling only hands over ones that do
                continue
            by_merge_request.setdefault((event.effective_repo_id(run.repo_id), iid), []).append(event)
        for (repo_id, iid), events in by_merge_request.items():
            *earlier, latest = events
            try:
                replies = MergeRequestReplies(RepoClient.create_instance())
                with site_settings.in_instance_default():
                    answer = replies.answer(run, asker=latest.author_username)
                    answer_id = replies.reply_in_thread(repo_id, latest, answer)
                    pointer = _(ANSWERED_IN_ANOTHER_THREAD) % {"url": replies.reply_url(latest, answer_id)}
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
    of ``DELIVERED_ONCE_KINDS`` whose run's agent acted fails at once. ``spends_attempt`` is ``False`` for a run its
    worker's shutdown stopped, whose events go back without spending one."""

    def __init__(self, events: QuerySet[InboxEvent], *, cause: str, spends_attempt: bool = True):
        self.events = events
        self.cause = cause
        self.spends_attempt = spends_attempt

    def record(self) -> None:
        """Put the events back for the next run, or fail the ones out of attempts or delivered once. SYNC ONLY."""
        events = list(self.events.annotate(acted_on=ExpressionWrapper(_ACTED_ON, output_field=BooleanField())))
        exhausted: list[InboxEvent] = []
        spent: list[InboxEvent] = []
        for event in events:
            if self.spends_attempt:
                event.attempts += 1
            if event.kind in JOB_KINDS:
                event.state, event.failure = EventState.FAILED, EventFailure.RUN_FAILED
            elif event.acted_on:  # ty: ignore[missing-attribute]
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
        if spent:
            logger.warning(
                "inbox: %d event(s) of thread_id=%s failed for good, as the agent of their run acted (%s): %s",
                len(spent),
                spent[0].session_id,
                self.cause,
                ", ".join(f"{event.kind}:{event.source_key}" for event in spent),
            )
        unfixed = [event for event in exhausted if event.kind == EventKind.CI_FAILED and event.wake]
        on_merge_request = [event for event in unfixed if event.merge_request_iid is not None]
        mentions = [
            event
            for event in [*exhausted, *spent]
            if event.kind == EventKind.MENTION and event.merge_request_iid is not None
        ]
        sessions = Session.objects.only("thread_id", "parent_id", "repo_id", "user").in_bulk({
            event.session_id for event in [*unfixed, *mentions]
        })
        self._forget_examined(unfixed, sessions)
        self._note_unfixed_ci_failures(on_merge_request, sessions)
        self._tell_parents_nothing_was_pushed(on_merge_request, sessions)
        self._tell_mentions_they_failed(mentions, sessions)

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
                if (session := sessions.get(event.session_id)) is not None
                and session.user_id is None
                and event.merge_request_iid is not None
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
        """Post the note that DAIV could not address them in the threads of mentions no run could answer. One that no
        plugin hook could check asks for the mention again."""
        from codebase.clients import RepoClient

        unchecked = set(
            Run.objects.filter(
                pk__in=[event.run_id for event in mentions], error_message=PROMPT_HOOKS_NEVER_STARTED_MESSAGE
            ).values_list("pk", flat=True)
        )
        for event in mentions:
            try:
                replies = MergeRequestReplies(RepoClient.create_instance())
                with site_settings.in_instance_default():
                    reason = _(PROMPT_HOOKS_NEVER_STARTED_MESSAGE) if event.run_id in unchecked else None
                    note = replies.unable_note(failure_message=reason)
                replies.reply_in_thread(event.effective_repo_id(sessions[event.session_id].repo_id), event, note)
            except Exception:
                logger.exception("inbox: could not tell mention event=%s that it failed", event.pk)


class MergeRequestReplies:
    """What DAIV posts on merge requests through ``client`` once a run ends. Its fixed text is in the active language,
    which a caller sets to the instance default."""

    def __init__(self, client: RepoClient):
        self.client = client

    @classmethod
    def comment_on_merge_requests(
        cls, merge_requests: Iterable[tuple[str, int]], body: Callable[[MergeRequestReplies], str]
    ) -> None:
        """Post ``body``, written in the instance default, on each ``(repo_id, iid)`` merge request; a failed post is
        logged and the next one is still tried."""
        from codebase.clients import RepoClient

        for repo_id, iid in sorted(merge_requests):
            try:
                replies = cls(RepoClient.create_instance())
                with site_settings.in_instance_default():
                    text = body(replies)
                replies.client.create_merge_request_comment(repo_id, iid, text)
            except Exception:
                logger.exception("inbox: could not comment on %s!%s", repo_id, iid)

    @classmethod
    def comment_on_events(
        cls, events: Iterable[InboxEvent], run: Run, body: Callable[[MergeRequestReplies], str]
    ) -> None:
        """Post ``body`` on each merge request one of ``events``, of ``run``'s session, names."""
        cls.comment_on_merge_requests(
            {
                (event.effective_repo_id(run.repo_id), event.merge_request_iid)
                for event in events
                if event.merge_request_iid is not None
            },
            body,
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

        iid = mention.merge_request_iid
        if iid is None:  # a mention always names a merge request; callers only pass ones that do
            return None
        thread = CommentThread(mention.payload["discussion_id"], on_diff=mention.payload.get("is_diff", False))
        return self.client.create_merge_request_comment(repo_id, iid, body, reply_to=thread)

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
