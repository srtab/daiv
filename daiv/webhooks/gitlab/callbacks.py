import logging
from functools import cached_property
from typing import Literal

from sessions.auto_archive import MergeArchive
from sessions.inbox.ownership import Ownerships
from sessions.pipeline_watch.judgment import JUDGEABLE_PIPELINE_STATUSES
from sessions.pipeline_watch.service import PipelineWatch
from sessions.repo_state import aforget_merge_request
from sessions.submodule_merges import SubmoduleMerges

from codebase.base import GitPlatform, NoteType
from codebase.base import Note as PlatformNote
from codebase.base import User as PlatformUser
from codebase.clients import RepoClient
from codebase.clients.base import PLATFORM_ERRORS, Emoji
from codebase.clients.gitlab.utils import CHILD_PIPELINE_SOURCE
from codebase.repo_config import RepositoryConfig
from codebase.utils import note_mentions_daiv
from core.constants import BOT_LABELS, has_bot_label, has_max_label
from webhooks.actors import may_comment, may_trigger
from webhooks.callbacks import BaseCallback
from webhooks.dispatch import Author, Mention, dispatch_issue_run, dispatch_mr_comment, dispatch_mr_comment_run

from .models import (  # noqa: TC001
    Issue,
    IssueAction,
    IssueChanges,
    MergeRequest,
    MergeRequestAction,
    MergeRequestEvent,
    Note,
    NoteableType,
    NoteAction,
    PipelineEvent,
    Project,
    User,
)

logger = logging.getLogger("daiv.webhooks")


def _author(user: User | PlatformUser) -> Author:
    return Author(provider=GitPlatform.GITLAB, uid=user.id, username=user.username)


class GitLabCallback(BaseCallback):
    """
    Base class for GitLab callbacks.
    """

    project: Project

    @cached_property
    def _repo_config(self) -> RepositoryConfig:
        return RepositoryConfig.get_config(self.project.path_with_namespace)

    @property
    def _client(self) -> RepoClient:
        return RepoClient.create_instance()


class IssueCallback(GitLabCallback):
    """
    Gitlab Issue Webhook
    """

    object_kind: Literal["issue", "work_item"]
    user: User
    object_attributes: Issue
    changes: IssueChanges | None = None

    def accept_callback(self) -> bool:
        """
        Check the payload first, then the repository configuration, then the issue's reactions: each step costs more
        platform calls than the one before, and most issue events stop at the payload.
        """
        if not (
            self.object_kind == "issue"
            and self.object_attributes.type == "Issue"
            and self.object_attributes.state == "opened"
            and self.object_attributes.action in [IssueAction.OPEN, IssueAction.UPDATE]
        ):
            return False

        # For UPDATE action, only accept if labels were changed and a DAIV label was added
        if self.object_attributes.action == IssueAction.UPDATE:
            if self.changes is None or self.changes.labels is None:
                logger.debug("Issue update without label changes, ignoring")
                return False

            previous_labels = {label.title.lower() for label in self.changes.labels.previous}
            added_labels = [
                label.title for label in self.changes.labels.current if label.title.lower() not in previous_labels
            ]
            if not has_bot_label(added_labels):
                logger.debug("No DAIV label was added in this update, ignoring")
                return False

        # For OPEN action, check if issue has DAIV label
        elif not has_bot_label(self.object_attributes.label_names):
            return False

        if not self._repo_config.issue_addressing.enabled:
            return False

        if not may_trigger(self._repo_config, self.project.path_with_namespace, self._actor):
            return False

        # Check if DAIV has already reacted to the issue (prevents re-launching when label is removed and re-added)
        if self._client.has_issue_reaction(self.project.path_with_namespace, self.object_attributes.iid, Emoji.EYES):
            logger.info(
                "Skipping issue %s#%s: DAIV has already reacted to this issue",
                self.project.path_with_namespace,
                self.object_attributes.iid,
            )
            return False

        return True

    async def process_callback(self):
        """
        Trigger the task to address the issue.
        """
        if (actor := self._actor) is None:
            return
        await dispatch_issue_run(
            client=self._client,
            repo_id=self.project.path_with_namespace,
            issue_iid=self.object_attributes.iid,
            title=self.object_attributes.title,
            use_max=has_max_label(self.object_attributes.label_names),
            author=_author(actor),
        )

    @cached_property
    def _actor(self) -> PlatformUser | None:
        """
        Who asked for the run, as GitLab records it: the author of an issue opened with a DAIV label, else whoever last
        added one. ``None`` when GitLab can't say.
        """
        repo_id, iid = self.project.path_with_namespace, self.object_attributes.iid
        try:
            if self.object_attributes.action == IssueAction.OPEN:
                return self._client.get_issue(repo_id, iid).author
            return self._client.get_issue_labeler(repo_id, iid, BOT_LABELS)
        except PLATFORM_ERRORS:
            logger.warning("Could not read who labeled issue %s#%s", repo_id, iid, exc_info=True)
            return None


class NoteCallback(GitLabCallback):
    """
    Gitlab Note Webhook
    """

    object_kind: Literal["note"]
    user: User
    merge_request: MergeRequest | None = None
    issue: Issue | None = None
    object_attributes: Note

    def accept_callback(self) -> bool:
        """
        Check if the webhook is accepted, judging the note as GitLab has it. A note that mentions DAIV is checked for
        who may trigger it; any other note on a merge request is accepted from anyone but DAIV, for the session that
        owns it to remember.
        """
        if (
            self.object_attributes.noteable_type not in [NoteableType.ISSUE, NoteableType.MERGE_REQUEST]
            or self.object_attributes.system
            or self.user.id == self._client.current_user.id
            or not (self._is_issue_comment or self._is_merge_request_note)
        ):
            return False
        return may_comment(
            self._repo_config,
            self.project.path_with_namespace,
            self._platform_note,
            self._client.current_user,
            on_merge_request=self._is_merge_request_note,
        )

    async def process_callback(self):
        """
        Trigger the task to address the review feedback, issue comment or slash command, or remember a comment on a
        merge request a session owns.

        GitLab Note Webhook is called multiple times, one per note/discussion.
        """
        if (platform_note := self._platform_note) is None:
            return
        mention = Mention(note_id=self.object_attributes.id, comment_id=self.object_attributes.discussion_id)
        if self.issue and self._is_issue_comment:
            await dispatch_issue_run(
                client=self._client,
                repo_id=self.project.path_with_namespace,
                issue_iid=self.issue.iid,
                title=self.issue.title,
                use_max=has_max_label(self.issue.label_names),
                author=_author(platform_note.author),
                mention=mention,
            )
        elif self.merge_request and self._is_merge_request_note:
            note = Mention(
                note_id=self.object_attributes.id,
                comment_id=self.object_attributes.discussion_id,
                body=platform_note.body,
                web_url=self.object_attributes.url,
                on_diff=self.object_attributes.type == NoteType.DIFF_NOTE,
                location=position.location if (position := self.object_attributes.position) else None,
            )
            if not self._mentions_daiv:
                await dispatch_mr_comment(
                    client=self._client,
                    repo_id=self.project.path_with_namespace,
                    merge_request_iid=self.merge_request.iid,
                    title=self.merge_request.title,
                    author=_author(platform_note.author),
                    comment=note,
                )
                return
            await dispatch_mr_comment_run(
                client=self._client,
                repo_id=self.project.path_with_namespace,
                merge_request_iid=self.merge_request.iid,
                ref=self.merge_request.source_branch,
                title=self.merge_request.title,
                use_max=has_max_label(self.merge_request.label_names),
                author=_author(platform_note.author),
                mention=note,
            )

    @cached_property
    def _platform_note(self) -> PlatformNote | None:
        """
        The note as GitLab has it, read by the payload's ids: its author and text, not the payload's, are what DAIV
        acts on. ``None`` when GitLab has no such note.
        """
        repo_id, note_id = self.project.path_with_namespace, self.object_attributes.id
        try:
            if self.object_attributes.noteable_type == NoteableType.ISSUE and self.issue is not None:
                return self._client.get_issue_note(repo_id, self.issue.iid, note_id)
            if self.merge_request is not None:
                return self._client.get_merge_request_note(
                    repo_id, self.merge_request.iid, note_id, on_diff=self.object_attributes.type == NoteType.DIFF_NOTE
                )
        except PLATFORM_ERRORS:
            logger.warning("Could not read note %s on %s", note_id, repo_id, exc_info=True)
        return None

    @cached_property
    def _mentions_daiv(self) -> bool:
        """Whether the note mentions DAIV as GitLab has it."""
        note = self._platform_note
        return note is not None and note_mentions_daiv(note.body, self._client.current_user)

    @cached_property
    def _payload_mentions_daiv(self) -> bool:
        return note_mentions_daiv(self.object_attributes.note, self._client.current_user)

    @cached_property
    def _is_merge_request_note(self) -> bool:
        """
        Accept any note on an open merge request: dispatch decides what a mention, a diff comment or a comment that
        mentions no one concerns, since that depends on whether a session owns the merge request.
        """
        return bool(
            self._repo_config.pull_request_assistant.enabled
            and self.object_attributes.noteable_type == NoteableType.MERGE_REQUEST
            and self.object_attributes.action in [NoteAction.CREATE, NoteAction.UPDATE]
            and self.merge_request
            and self.merge_request.state == "opened"
        )

    @cached_property
    def _is_issue_comment(self) -> bool:
        """
        Accept the webhook if the note is an issue comment that mentions DAIV.
        """
        return bool(
            self._repo_config.issue_addressing.enabled
            and self.object_attributes.noteable_type == NoteableType.ISSUE
            and self.object_attributes.action == NoteAction.CREATE
            and self.issue
            and self.issue.state == "opened"
            and self._payload_mentions_daiv
        )


class MergeRequestCallback(GitLabCallback):
    """
    Gitlab Merge Request Webhook: the merge request the session page caches for its branch, merge metrics for merges
    into the default branch, and the merge, close, reopen and draft toggle of a merge request a session owns.
    """

    object_kind: Literal["merge_request"]
    user: User
    object_attributes: MergeRequestEvent

    def accept_callback(self) -> bool:
        """
        Accept an open, a merge, a close, a reopen or an update; ``process_callback`` decides what each one concerns.
        """
        return self.object_attributes.action in (
            MergeRequestAction.OPEN,
            MergeRequestAction.MERGE,
            MergeRequestAction.CLOSE,
            MergeRequestAction.REOPEN,
            MergeRequestAction.UPDATE,
        )

    @property
    def _merged_into_default_branch(self) -> bool:
        return (
            self.object_attributes.action == MergeRequestAction.MERGE
            and self.object_attributes.state == "merged"
            and bool(self.project.default_branch)
            and self.object_attributes.target_branch == self.project.default_branch
        )

    async def process_callback(self):
        """
        Forget the merge request cached for its source branch, which is all an open concerns. Then record merge metrics
        for a merge into the default branch, settle the submodules DAIV published on the merge request, tell the session
        owning it, and archive every session that worked on a merged one.
        """
        repo_id, iid = self.project.path_with_namespace, self.object_attributes.iid
        await aforget_merge_request(repo_id, self.object_attributes.source_branch)
        if self.object_attributes.action == MergeRequestAction.OPEN:
            return
        if self._merged_into_default_branch:
            await self._record_merge_metrics()
        if self.object_attributes.action == MergeRequestAction.UPDATE:
            if (draft := self.object_attributes.is_draft) is not None:
                await Ownerships(repo_id).aset_draft(iid, draft=draft)
            return
        if self.object_attributes.action == MergeRequestAction.REOPEN:
            await Ownerships(repo_id).areopen(
                iid, by_username=self.user.username, draft=self.object_attributes.is_draft
            )
            return
        merged = self.object_attributes.action == MergeRequestAction.MERGE
        if merged:
            await SubmoduleMerges(repo_id, iid).amark_merged()
        else:
            await SubmoduleMerges(repo_id, iid).aclose()
        await Ownerships(repo_id).aclose(
            iid, merged=merged, by_username=self.user.username, target_branch=self.object_attributes.target_branch
        )
        if merged:
            await MergeArchive(repo_id, iid).aarchive()

    async def _record_merge_metrics(self):
        from codebase.tasks import record_merge_metrics_task

        await record_merge_metrics_task.aenqueue(
            repo_id=self.project.path_with_namespace,
            merge_request_iid=self.object_attributes.iid,
            title=self.object_attributes.title,
            source_branch=self.object_attributes.source_branch,
            target_branch=self.object_attributes.target_branch,
            merged_at=self.object_attributes.merged_at or "",
            platform="gitlab",
        )


class PushCallback(GitLabCallback):
    """
    Gitlab Push Webhook: a push to the default branch invalidates the repository configuration cache, and a push to
    the branch of a merge request a session owns is weighed for that session.
    """

    object_kind: Literal["push"]
    checkout_sha: str | None = None
    ref: str
    before: str = ""
    after: str = ""
    user_username: str = ""
    total_commits_count: int = 0

    def accept_callback(self) -> bool:
        """
        Accept a push to a branch; a tag push concerns neither the configuration nor a merge request.
        """
        return self.ref.startswith("refs/heads/")

    async def process_callback(self):
        branch = self.ref.removeprefix("refs/heads/")
        if branch == self.project.default_branch:
            RepositoryConfig.invalidate_cache(self.project.path_with_namespace)
        elif self.after and set(self.after) != {"0"}:
            await Ownerships(self.project.path_with_namespace).aschedule_push_classification(
                branch=branch,
                before=self.before,
                after=self.after,
                pusher_username=self.user_username,
                commit_count=self.total_commits_count,
            )


class PipelineCallback(GitLabCallback):
    """
    GitLab Pipeline Webhook for babysitting CI on merge requests DAIV published.
    """

    object_kind: Literal["pipeline"]
    user: User
    object_attributes: PipelineEvent

    def accept_callback(self) -> bool:
        """Accept pipelines the judge has an outcome for, whatever the watch switches say: with the watch off a result
        is still remembered, and the evaluation reads the switches to keep it from waking anyone.

        A child pipeline is not accepted: it runs on its parent's ref and commit, and the merge request's result is
        its parent's, which a ``strategy: depend`` child reaches.

        Deliberately does *not* reject pipelines attributed to DAIV: the service-account
        heal on ephemeral-token repos makes those the ones worth watching.
        """
        return (
            self.object_attributes.source != CHILD_PIPELINE_SOURCE
            and self.object_attributes.status in JUDGEABLE_PIPELINE_STATUSES
        )

    async def process_callback(self):
        await PipelineWatch(self.project.path_with_namespace).arequest_evaluation(
            ref=self.object_attributes.ref, pipeline_id=self.object_attributes.id
        )
