"""Posting an event to a session's inbox, the only way in."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.db import transaction

from asgiref.sync import sync_to_async

from sessions.auto_archive import MergeArchive
from sessions.inbox.drain import Drain
from sessions.inbox.kinds import KEY_MAX_LENGTH, OWN_RUN_KINDS, WAKING_KINDS, EventContent, SourceKey, Subject
from sessions.inbox.next_runs import NextRuns
from sessions.live.notify import session_changed
from sessions.models import EventKind, EventState, InboxEvent, Run, Session

if TYPE_CHECKING:
    import uuid
    from collections.abc import Mapping

    from accounts.models import User
    from sessions.inbox.kinds import DelegatedOutcome
    from sessions.models import QuietReason

logger = logging.getLogger("daiv.sessions")


@dataclass(frozen=True)
class PostResult:
    """``run_id`` is the run that will handle or took the event: the session's next run when it is busy, the run the
    drain started when it was idle and nothing held the caller's transaction open, else ``None``."""

    event: InboxEvent
    created: bool
    run_id: uuid.UUID | None


class Inbox:
    """A session's inbox, the only way in for events."""

    def __init__(self, thread_id: str):
        self.thread_id = thread_id

    def post(
        self,
        *,
        kind: str,
        source_key: str,
        payload: Mapping[str, Any],
        wake: bool,
        subject: str = "",
        ref: str = "",
        merge_request_iid: int | None = None,
        repo_id: str = "",
        reason: QuietReason | None = None,
        author: User | None = None,
        author_username: str = "",
        author_provider: str = "",
        author_uid: str = "",
    ) -> PostResult:
        """Record an event for the session, once per ``source_key``, and drain the session once it commits
        when the event wakes the agent. SYNC ONLY; :meth:`apost` is the async interface.

        A waking event on a busy session joins the session's next run for the event's branch and requester
        (:meth:`sessions.inbox.requester.Requester.of_event`), which is created when there is none yet. A waking event
        with no ``ref`` concerns the session's own branch. ``repo_id`` is the repository of the merge request the
        event concerns, stored only when it is not the session's own: ``ref`` and ``merge_request_iid`` are then that
        repository's, and the event waits for the session's next run on its own branch
        (:meth:`sessions.inbox.next_runs.NextRuns.branch_of`). ``author_provider``/``author_uid``: the platform account
        of an author no DAIV user is linked to. A follow-up job unarchives a session a merge archived
        (:meth:`sessions.auto_archive.MergeArchive.reopen`); any other event leaves it archived.

        Raises ``ValueError`` for an invalid payload, ``wake`` on a kind that never wakes, or a kind posted with its own
        run (:meth:`sessions.inbox.leg_follow_ups.LegFollowUps.post`,
        :meth:`sessions.inbox.merge_request_jobs.MergeRequestJobs.post`), and
        ``Session.DoesNotExist`` when there is no such session.
        """
        if kind in OWN_RUN_KINDS:
            raise ValueError(f"a {kind} is posted with its own run")
        EventContent(kind, payload).validate_payload()
        if wake and kind not in WAKING_KINDS:
            raise ValueError(f"a {kind} event never wakes the agent")
        fields = {
            "kind": kind,
            "source_key": source_key[:KEY_MAX_LENGTH],
            "payload": dict(payload),
            "subject": subject,
            "merge_request_iid": merge_request_iid,
            "reason": reason or "",
            "author": author,
            "author_username": author_username,
            "author_provider": author_provider,
            "author_uid": author_uid,
        }
        with transaction.atomic():
            session = Session.objects.select_for_update().get(pk=self.thread_id)
            if kind == EventKind.FOLLOW_UP_JOB:
                MergeArchive.reopen(session)
            event = InboxEvent(
                session=session,
                wake=wake,
                ref=ref or (session.ref if wake else ""),
                repo_id="" if repo_id == session.repo_id else repo_id,
                **fields,
            )
            InboxEvent.objects.bulk_create([event], ignore_conflicts=True)
            stored = InboxEvent.objects.get(session=session, source_key=event.source_key)
            if stored.pk != event.pk:
                return PostResult(event=stored, created=False, run_id=stored.run_id)
            session_changed(self.thread_id)
            if wake:
                NextRuns(session).join(stored)
                transaction.on_commit(Drain(self.thread_id).start_logged, robust=True)
        if wake and stored.run_id is None:
            stored.run_id = InboxEvent.objects.filter(pk=stored.pk).values_list("run_id", flat=True).first()
        return PostResult(event=stored, created=True, run_id=stored.run_id)

    async def apost(
        self,
        *,
        kind: str,
        source_key: str,
        payload: Mapping[str, Any],
        wake: bool,
        subject: str = "",
        ref: str = "",
        merge_request_iid: int | None = None,
        repo_id: str = "",
        reason: QuietReason | None = None,
        author: User | None = None,
        author_username: str = "",
        author_provider: str = "",
        author_uid: str = "",
    ) -> PostResult:
        return await sync_to_async(self.post)(
            kind=kind,
            source_key=source_key,
            payload=payload,
            wake=wake,
            subject=subject,
            ref=ref,
            merge_request_iid=merge_request_iid,
            repo_id=repo_id,
            reason=reason,
            author=author,
            author_username=author_username,
            author_provider=author_provider,
            author_uid=author_uid,
        )

    @classmethod
    def post_delegated_ci_outcome(
        cls,
        child: Session,
        *,
        repo_id: str,
        merge_request_iid: int,
        pipeline_id: int,
        outcome: DelegatedOutcome,
        web_url: str,
    ) -> None:
        """Remind ``child``'s parent session, when it has one, how CI ended on ``repo_id``'s merge request
        ``merge_request_iid``, which ``child`` owns. Logs a failure instead of raising, since the child's own event
        already landed. SYNC ONLY."""
        if child.parent_id is None:
            return
        try:
            cls(child.parent_id).post(
                kind=EventKind.DELEGATED_CI_OUTCOME,
                source_key=SourceKey.child_ci(child.thread_id, pipeline_id, outcome),
                payload={
                    "child_thread_id": child.thread_id,
                    "merge_request_iid": merge_request_iid,
                    "outcome": outcome,
                    "web_url": web_url,
                },
                wake=False,
                subject=Subject.child_ci(child.thread_id, merge_request_iid),
                repo_id=repo_id,
            )
        except Exception:
            logger.exception(
                "inbox: could not tell the parent of thread_id=%s how CI ended on !%s",
                child.thread_id,
                merge_request_iid,
            )

    @classmethod
    async def apost_delegated_ci_outcome(
        cls,
        child: Session,
        *,
        repo_id: str,
        merge_request_iid: int,
        pipeline_id: int,
        outcome: DelegatedOutcome,
        web_url: str,
    ) -> None:
        await sync_to_async(cls.post_delegated_ci_outcome)(
            child,
            repo_id=repo_id,
            merge_request_iid=merge_request_iid,
            pipeline_id=pipeline_id,
            outcome=outcome,
            web_url=web_url,
        )

    @classmethod
    def post_no_push(cls, child: Session, ci_failure: InboxEvent) -> None:
        """Remind ``child``'s parent that the runs ``ci_failure`` woke pushed nothing
        (:meth:`post_delegated_ci_outcome`). SYNC ONLY."""
        iid = ci_failure.merge_request_iid
        if iid is None:  # a CI failure that woke a run is about a merge request; settling only passes such ones
            return
        cls.post_delegated_ci_outcome(
            child,
            repo_id=ci_failure.effective_repo_id(child.repo_id),
            merge_request_iid=iid,
            pipeline_id=ci_failure.payload["pipeline_id"],
            outcome="no_push",
            web_url=ci_failure.payload.get("web_url", ""),
        )

    def attach_next_run(self, event: InboxEvent) -> Run | None:
        """The run that handles the waking ``event``: the one it joined or that took it, else, while its session is
        busy, its branch's next run, created when there is none. ``None`` when the event cannot run (it failed or was
        dismissed), the session is idle, or an older queued run holds the branch's place. SYNC ONLY.

        For a caller that must answer with a run when the drain on post did not start one: the slot may have been
        claimed after the post committed, which leaves the event waiting with no run to name."""
        with transaction.atomic():
            session = Session.objects.select_for_update().get(pk=event.session_id)
            event = InboxEvent.objects.select_related("author", "run").get(pk=event.pk)
            if event.run_id is not None or event.state != EventState.PENDING:
                return event.run
            if (run := NextRuns(session).join(event)) is not None:
                session_changed(session.thread_id)
                transaction.on_commit(Drain(session.thread_id).start_logged, robust=True)
            return run

    async def aattach_next_run(self, event: InboxEvent) -> Run | None:
        return await sync_to_async(self.attach_next_run)(event)
