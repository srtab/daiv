"""Where a run on a merge request goes: the session that owns the merge request, else the merge request's own.

A comment on a merge request a session owns goes to that session's inbox: a mention as a waking event, any other
comment as a remembered one, and a job (:class:`~sessions.merge_request_runs.starter.Request`,
:meth:`MergeRequestRuns.astart_job`) as a ``merge_request_job`` with its own run
(:mod:`sessions.inbox.merge_request_jobs`). Otherwise a mention, in the conversation or on the diff, or a job starts
an addressor run in the merge request's session
(:class:`~sessions.merge_request_runs.starter.RunStarter`). A trigger on an archived session starts nothing; a mention
is answered once, linking the session, and a job is told through its outcome, with nothing posted on the merge request.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from asgiref.sync import sync_to_async

from codebase.base import GitPlatform, Scope
from codebase.clients.base import PLATFORM_ERRORS, CommentThread, is_not_found
from sessions.admission import acheck_model_available, check_agent_override, fill_account_defaults
from sessions.inbox import kinds
from sessions.inbox.merge_request_jobs import ARCHIVED, MergeRequestJobRefused, MergeRequestJobs
from sessions.inbox.ownership import Ownerships
from sessions.inbox.post import Inbox
from sessions.merge_request_runs.starter import Mention, Request, RunStarter, StartOutcome
from sessions.merge_request_runs.tasks import address_merge_request_task
from sessions.models import EventKind, Run, RunStatus, Session, SessionOrigin
from sessions.review_entries import ReviewEntries
from sessions.services import BatchSubmitFailure

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from codebase.clients import RepoClient
    from core.backends.deduplicating import DeduplicatingTask
    from sessions.merge_request_runs.starter import Caller
    from sessions.models import MergeRequestOwnership

logger = logging.getLogger("daiv.sessions")

NOT_FOUND = "Merge request !{iid} was not found in {repo_id}."
NOT_OPEN = "Merge request !{iid} is {state}."
UNREADABLE = "Merge request !{iid} of {repo_id} could not be read; try again."
SESSION_ARCHIVED = "The DAIV session of merge request !{iid} is archived. Unarchive it to run jobs on it: {url}"
NOT_STARTED = "The job on merge request !{iid} could not start."


class MergeRequestRuns:
    """Starts runs on one merge request, where a mention by the caller would run (FR-006)."""

    def __init__(self, client: RepoClient, repo_id: str, merge_request_iid: int):
        self.client = client
        self.repo_id = repo_id
        self.merge_request_iid = merge_request_iid
        self.starter = RunStarter(repo_id=repo_id, scope=Scope.MERGE_REQUEST, iid=merge_request_iid)

    async def astart(
        self, caller: Caller, mention: Mention, *, title: str, ref: str | None = None, use_max: bool = False
    ) -> StartOutcome:
        """Address ``mention`` in the session that owns the merge request when one does, else in the merge request's
        own session.

        ``ref`` is the merge request's working branch, ``None`` when the caller doesn't know it (GitHub's
        ``issue_comment``); it is then fetched, and left blank if that fails, since the run is still worth starting.
        ``use_max`` runs it on the site's max model either way: a mention for the owning session carries that model for
        the run that takes it.
        """
        if (ownership := await Ownerships(self.repo_id).afind_open(self.merge_request_iid, title=title)) is not None:
            assert ownership.session is not None  # find_open makes a session for a deleted owning one
            thread_id = ownership.session.thread_id
            if ownership.session.archived_at is not None:
                await RunStarter.areply_archived(self._reply_under(mention), caller, thread_id, note_id=mention.note_id)
                return StartOutcome(thread_id=thread_id, archived=True)
            created = await self._apost_comment(ownership, caller, mention, kind=EventKind.MENTION, use_max=use_max)
            return StartOutcome(thread_id=thread_id, started=created)
        if ref is None:
            ref = await self._afetch_working_branch()
        # Every task is a DeduplicatingTask at runtime: the configured backend's ``task_class`` builds each one.
        task = cast("DeduplicatingTask", address_merge_request_task)
        return await self.starter.astart(
            task,
            caller,
            use_max=use_max,
            task_kwargs={
                "merge_request_id": self.merge_request_iid,
                "request_key": self._source_key(mention),
                "mention_comment_id": mention.comment_id,
                "mention_note_id": mention.note_id,
                "mention_location": mention.location.model_dump() if mention.location else None,
            },
            trigger_type=SessionOrigin.MR_WEBHOOK,
            title=title,
            reply=self._reply_under(mention),
            ref=ref,
            reviews=ReviewEntries.is_review_request(mention.body),
        )

    async def astart_job(
        self,
        caller: Caller,
        request: Request,
        *,
        title: str,
        ref: str,
        merge_request_web_url: str = "",
        head_sha: str = "",
    ) -> StartOutcome:
        """Start ``request`` on the merge request's branch ``ref``: as a ``merge_request_job`` with a run of its own in
        the session that owns the merge request when one does, in the environment it names, else the session's; else
        in the merge request's own session, in the environment it was admitted with. An archived session refuses it,
        and nothing is posted on the merge request.

        Raises :class:`~sessions.inbox.merge_request_jobs.MergeRequestJobRefused` with the merge request's state when it
        finds the merge request merged or closed in the owning session.

        ``head_sha`` is the merge request's head when the caller read it, where a ``/code-review`` shows queued.

        A job that opens the merge request's session takes a service account's defaults for the model and thinking
        level it leaves empty, and is refused with
        :class:`~sessions.admission.UnusableDefaultModelError` while the default model can't be used.
        """
        if (ownership := await Ownerships(self.repo_id).afind_open(self.merge_request_iid, title=title)) is not None:
            return await self._apost_job(ownership, caller, request, merge_request_web_url, head_sha)
        defaults = None
        if not await Session.objects.filter(pk=self.starter.thread_id).aexists():
            defaults = fill_account_defaults(caller.user, request.agent_model, request.agent_thinking_level)
            await defaults.arefuse_unusable()
            model, level = check_agent_override(defaults.agent_model, defaults.agent_thinking_level)
            await acheck_model_available(model, [self.repo_id])
            request = replace(request, agent_model=model, agent_thinking_level=level)
        task = cast("DeduplicatingTask", address_merge_request_task)
        outcome = await self.starter.astart(
            task,
            caller,
            use_max=False,
            task_kwargs={
                "merge_request_id": self.merge_request_iid,
                "request_key": request.request_key,
                "prompt": request.prompt,
                "requester_username": caller.username,
                "agent_model": request.agent_model or None,
                "agent_thinking_level": request.agent_thinking_level or None,
                "references": list(request.references),
                "mcp_overrides": request.mcp_overrides,
            },
            trigger_type=request.trigger_type,
            title=title,
            reply=None,
            ref=ref,
            request=request,
            merge_request_web_url=merge_request_web_url,
            reviews=ReviewEntries.is_review_request(request.prompt),
            head_sha=head_sha,
        )
        if defaults is not None:
            await defaults.aaccepted()
        return outcome

    async def _apost_job(
        self,
        ownership: MergeRequestOwnership,
        caller: Caller,
        request: Request,
        merge_request_web_url: str,
        head_sha: str,
    ) -> StartOutcome:
        assert ownership.session is not None  # find_open makes a session for a deleted owning one
        thread_id = ownership.session.thread_id
        try:
            run = await MergeRequestJobs(thread_id, self.repo_id, self.merge_request_iid).apost(
                caller,
                request,
                ref=ownership.source_branch,
                merge_request_web_url=merge_request_web_url,
                head_sha=head_sha,
            )
        except MergeRequestJobRefused as refused:
            if refused.reason != ARCHIVED:
                raise
            logger.info("Ignoring a job on session %s: it is archived", thread_id)
            return StartOutcome(thread_id=thread_id, archived=True)
        return StartOutcome(thread_id=thread_id, started=True, run=run)

    async def asubmit_job(self, caller: Caller, request: Request) -> Run | BatchSubmitFailure:
        """Start ``request`` on the merge request (:meth:`astart_job`), or say why it can't: the merge request is
        missing from the repository, merged or closed, its session is archived, or its run failed before it could
        start. A refusal posts nothing on the merge request."""

        def refused(error: str) -> BatchSubmitFailure:
            return BatchSubmitFailure(repo_id=self.repo_id, ref="", error=error)

        iid = self.merge_request_iid
        try:
            merge_request = await sync_to_async(self.client.get_merge_request)(self.repo_id, iid)
        except PLATFORM_ERRORS as err:
            if is_not_found(err):
                return refused(NOT_FOUND.format(iid=iid, repo_id=self.repo_id))
            logger.exception("Failed to read merge request %s!%s for a job", self.repo_id, iid)
            return refused(UNREADABLE.format(iid=iid, repo_id=self.repo_id))
        if not (state := MergeRequestJobs.state_of(merge_request)).is_open:
            return refused(NOT_OPEN.format(iid=iid, state=state.value))
        try:
            outcome = await self.astart_job(
                caller,
                request,
                title=merge_request.title,
                ref=merge_request.working_branch,
                merge_request_web_url=merge_request.web_url or "",
                head_sha=merge_request.sha or "",
            )
        except MergeRequestJobRefused as job_refused:
            return refused(NOT_OPEN.format(iid=iid, state=job_refused.reason))
        if outcome.archived:
            url = await sync_to_async(RunStarter.session_url)(outcome.thread_id)
            return refused(SESSION_ARCHIVED.format(iid=iid, url=url))
        if (run := outcome.run) is None:
            return refused(NOT_STARTED.format(iid=iid))
        if run.status == RunStatus.FAILED:
            return refused(MergeRequestJobs.caller_failure_message(run) or NOT_STARTED.format(iid=iid))
        return run

    async def aremember(self, caller: Callable[[], Awaitable[Caller]], comment: Mention, *, title: str) -> None:
        """Remember a comment that did not mention DAIV in the session that owns the merge request, by the caller
        ``caller`` resolves once a session does; with no such session it concerns no one."""
        if (ownership := await Ownerships(self.repo_id).afind_open(self.merge_request_iid, title=title)) is not None:
            await self._apost_comment(ownership, await caller(), comment, kind=EventKind.COMMENT)

    def _is_review_comment(self, comment: Mention) -> bool:
        """A GitHub review comment, numbered apart from conversation comments."""
        return comment.on_diff and self.client.git_platform == GitPlatform.GITHUB

    def _source_key(self, comment: Mention) -> str:
        if self._is_review_comment(comment):
            return kinds.SourceKey.review_comment(comment.note_id)
        return kinds.SourceKey.note(comment.note_id)

    def _reply_under(self, mention: Mention):
        thread = CommentThread(mention.comment_id, on_diff=mention.on_diff)

        def reply(body: str) -> object:
            return self.client.create_merge_request_comment(self.repo_id, self.merge_request_iid, body, reply_to=thread)

        return reply

    async def _apost_comment(
        self, ownership: MergeRequestOwnership, caller: Caller, comment: Mention, *, kind: str, use_max: bool = False
    ) -> bool:
        """Post ``comment`` to the owning session's inbox, on the merge request's branch; returns whether it is new,
        since an edit keeps the comment's key. A remembered comment has a key of its own, so editing it to mention
        DAIV still wakes the session. With ``use_max`` the payload names the model and thinking level the drain runs
        it on."""
        review_comment = self._is_review_comment(comment)
        payload: dict[str, Any] = {
            "body": comment.body,
            "web_url": comment.web_url,
            "discussion_id": comment.comment_id,
            "is_diff": comment.on_diff,
            ("review_comment_id" if review_comment else "note_id"): comment.note_id,
        }
        if comment.location is not None:
            payload["location"] = comment.location.model_dump()
        if use_max:
            payload["agent_model"], payload["agent_thinking_level"] = RunStarter.pinned_max_model()
        source_key = self._source_key(comment)
        assert ownership.session is not None  # find_open makes a session for a deleted owning one
        result = await Inbox(ownership.session.thread_id).apost(
            kind=kind,
            source_key=source_key if kind == EventKind.MENTION else kinds.SourceKey.comment(source_key),
            payload=payload,
            wake=kind == EventKind.MENTION,
            ref=ownership.source_branch,
            merge_request_iid=ownership.merge_request_iid,
            repo_id=ownership.repo_id,
            **caller.author_fields,
        )
        return result.created

    async def _afetch_working_branch(self) -> str:
        try:
            merge_request = await sync_to_async(self.client.get_merge_request)(self.repo_id, self.merge_request_iid)
        except Exception:
            logger.exception(
                "Failed to resolve the working branch of merge request %s#%s", self.repo_id, self.merge_request_iid
            )
            return ""
        return merge_request.working_branch
