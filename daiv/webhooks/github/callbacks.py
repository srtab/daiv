import logging
from functools import cached_property
from typing import TYPE_CHECKING, Literal

from pydantic import Field
from sessions.auto_archive import MergeArchive
from sessions.inbox.ownership import Ownerships
from sessions.pipeline_watch.judgment import JUDGEABLE_PIPELINE_STATUSES
from sessions.pipeline_watch.service import PipelineWatch
from sessions.repo_state import aforget_merge_request
from sessions.submodule_merges import SubmoduleMerges

from codebase.base import GitPlatform
from codebase.base import Note as PlatformNote
from codebase.base import User as PlatformUser
from codebase.clients import RepoClient
from codebase.clients.base import PLATFORM_ERRORS, Emoji
from codebase.clients.github.client import github_conclusion_to_status
from codebase.repo_config import RepositoryConfig
from codebase.utils import note_mentions_daiv
from core.constants import BOT_LABELS, has_bot_label, has_max_label
from webhooks.actors import may_comment, may_trigger
from webhooks.callbacks import BaseCallback
from webhooks.dispatch import Author, Mention, dispatch_issue_run, dispatch_mr_comment, dispatch_mr_comment_run
from webhooks.github.models import (  # noqa: TC001
    Comment,
    Issue,
    Label,
    PullRequest,
    Pusher,
    Repository,
    ReviewComment,
    User,
    WorkflowRun,
)

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger("daiv.webhooks")


def _author(user: User | PlatformUser) -> Author:
    return Author(provider=GitPlatform.GITHUB, uid=user.id, username=user.username)


def _mentions_daiv(comment: PlatformNote | None, bot: PlatformUser) -> bool:
    return comment is not None and note_mentions_daiv(comment.body, bot)


def _edited_by_another(action: str, sender: User | None, author: User) -> bool:
    """An ``edited`` comment someone other than its author edited: the run would act as the author on others' words."""
    return action == "edited" and (sender is None or sender.id != author.id)


class GitHubCallback(BaseCallback):
    """
    Base class for GitHub callbacks.
    """

    repository: Repository

    @cached_property
    def _repo_config(self) -> RepositoryConfig:
        return RepositoryConfig.get_config(self.repository.full_name)

    @property
    def _client(self) -> RepoClient:
        return RepoClient.create_instance()

    def _read_comment(self, read: Callable[[], PlatformNote], comment_id: int) -> PlatformNote | None:
        """The comment as GitHub has it, read by the payload's ids: its author and text, not the payload's, decide a
        mention. ``None`` when GitHub has no such comment."""
        try:
            return read()
        except PLATFORM_ERRORS:
            logger.warning("Could not read comment %s on %s", comment_id, self.repository.full_name, exc_info=True)
            return None


class IssueCallback(GitHubCallback):
    """
    GitHub Issue Webhook for automatically address the issue.
    """

    action: Literal["opened", "edited", "reopened", "labeled", "closed"]
    issue: Issue
    label: Label | None = None
    sender: User

    def accept_callback(self) -> bool:
        """
        Check the payload first, then the repository configuration, then the issue's reactions: each step costs more
        platform calls than the one before, and most issue events stop at the payload.
        """
        if not (self.issue.state == "open" and self.action in ["opened", "labeled"]):
            return False

        # For labeled action, verify that a DAIV label was added
        if self.action == "labeled":
            if self.label is None:
                logger.warning("Labeled action received but no label field in payload")
                return False

            if not has_bot_label([self.label.name]):
                logger.debug("Label %s is not a DAIV label, ignoring", self.label.name)
                return False

        # For opened, check if issue has DAIV label
        elif not has_bot_label(self.issue.label_names):
            return False

        if not self._repo_config.issue_addressing.enabled:
            return False

        if not may_trigger(self._repo_config, self.repository.full_name, self._actor):
            return False

        # Check if DAIV has already reacted to the issue (prevents re-launching when label is removed and re-added)
        if self._client.has_issue_reaction(self.repository.full_name, self.issue.number, Emoji.EYES):
            logger.info(
                "Skipping issue %s#%s: DAIV has already reacted to this issue",
                self.repository.full_name,
                self.issue.number,
            )
            return False

        return True

    async def process_callback(self):
        if (actor := self._actor) is None:
            return
        await dispatch_issue_run(
            client=self._client,
            repo_id=self.repository.full_name,
            issue_iid=self.issue.number,
            title=self.issue.title,
            use_max=has_max_label(self.issue.label_names),
            author=_author(actor),
        )

    @cached_property
    def _actor(self) -> PlatformUser | None:
        """
        Who asked for the run, as GitHub records it: the author of an issue opened with a DAIV label, or whoever last
        added one. ``None`` when GitHub can't say.
        """
        repo_id, number = self.repository.full_name, self.issue.number
        try:
            if self.action == "opened":
                return self._client.get_issue(repo_id, number).author
            return self._client.get_issue_labeler(repo_id, number, BOT_LABELS)
        except PLATFORM_ERRORS:
            logger.warning("Could not read who labeled issue %s#%s", repo_id, number, exc_info=True)
            return None


class IssueCommentCallback(GitHubCallback):
    """
    GitHub Issue Comment Webhook for addressing issue follow-ups and merge request review feedback.
    """

    action: Literal["created", "edited", "deleted"]
    issue: Issue
    comment: Comment
    sender: User | None = None

    def accept_callback(self) -> bool:
        """
        Check if the webhook is accepted, judging the comment as GitHub has it. A comment that mentions DAIV is checked
        for who may trigger it; any other comment on a pull request is accepted from anyone but DAIV, for the session
        that owns it to remember.
        """
        if (
            self.action not in ["created", "edited"]
            or self.issue.state != "open"
            or self.comment.user.id == self._client.current_user.id
            or _edited_by_another(self.action, self.sender, self.comment.user)
            or not (self._is_issue_comment or self._is_merge_request_comment)
        ):
            return False
        return may_comment(
            self._repo_config,
            self.repository.full_name,
            self._platform_comment,
            self._client.current_user,
            on_merge_request=self._is_merge_request_comment,
        )

    async def process_callback(self):
        """
        Trigger the task to address the review feedback or issue comment like the plan approval use case, or remember
        a comment on a pull request a session owns.
        """
        if (platform_comment := self._platform_comment) is None:
            return
        mention = Mention(note_id=self.comment.id, comment_id=str(self.comment.id))
        if self._is_issue_comment:
            await dispatch_issue_run(
                client=self._client,
                repo_id=self.repository.full_name,
                issue_iid=self.issue.number,
                title=self.issue.title,
                use_max=has_max_label(self.issue.label_names),
                author=_author(platform_comment.author),
                mention=mention,
            )
        elif self._is_merge_request_comment:
            comment = Mention(
                note_id=self.comment.id,
                comment_id=str(self.comment.id),
                body=platform_comment.body,
                web_url=self.comment.html_url,
            )
            if not self._mentions_daiv:
                await dispatch_mr_comment(
                    client=self._client,
                    repo_id=self.repository.full_name,
                    merge_request_iid=self.issue.number,
                    title=self.issue.title,
                    author=_author(platform_comment.author),
                    comment=comment,
                )
                return
            await dispatch_mr_comment_run(
                client=self._client,
                repo_id=self.repository.full_name,
                merge_request_iid=self.issue.number,
                ref=None,
                title=self.issue.title,
                use_max=has_max_label(self.issue.label_names),
                author=_author(platform_comment.author),
                mention=comment,
            )

    @cached_property
    def _mentions_daiv(self) -> bool:
        """Whether the comment mentions DAIV as GitHub has it."""
        return _mentions_daiv(self._platform_comment, self._client.current_user)

    @cached_property
    def _payload_mentions_daiv(self) -> bool:
        return note_mentions_daiv(self.comment.body, self._client.current_user)

    @cached_property
    def _platform_comment(self) -> PlatformNote | None:
        repo_id, number, comment_id = self.repository.full_name, self.issue.number, self.comment.id
        if self.issue.is_pull_request():
            return self._read_comment(
                lambda: self._client.get_merge_request_note(repo_id, number, comment_id), comment_id
            )
        return self._read_comment(lambda: self._client.get_issue_note(repo_id, number, comment_id), comment_id)

    @property
    def _is_merge_request_comment(self) -> bool:
        """
        Accept any comment on an open pull request; dispatch decides what one without a mention concerns.
        """
        return bool(
            self._repo_config.pull_request_assistant.enabled
            and self.issue.is_pull_request()
            and self.issue.state == "open"
            and self.action in ["created", "edited"]
        )

    @cached_property
    def _is_issue_comment(self) -> bool:
        """
        Accept the webhook if the note is an issue comment that mentions DAIV.
        """
        return bool(
            self._repo_config.issue_addressing.enabled
            and self.issue.is_issue()
            and self.issue.state == "open"
            and self.action in ["created", "edited"]
            and self._payload_mentions_daiv
        )


class PullRequestReviewCommentCallback(GitHubCallback):
    """
    GitHub Pull Request Review Comment Webhook: a comment on a diff line. A mention goes where a conversation mention
    does; a comment without one reaches only a session owning the pull request, which remembers it from anyone but
    DAIV. The allowed usernames gate only a mention.
    """

    action: Literal["created", "edited", "deleted"]
    pull_request: PullRequest
    comment: ReviewComment
    sender: User | None = None

    def accept_callback(self) -> bool:
        if (
            self.action not in ("created", "edited")
            or self.pull_request.state != "open"
            or not self._repo_config.pull_request_assistant.enabled
            or self.comment.user.id == self._client.current_user.id
            or _edited_by_another(self.action, self.sender, self.comment.user)
        ):
            return False
        return may_comment(
            self._repo_config,
            self.repository.full_name,
            self._platform_comment,
            self._client.current_user,
            on_merge_request=True,
        )

    @cached_property
    def _mentions_daiv(self) -> bool:
        """Whether the comment mentions DAIV as GitHub has it."""
        return _mentions_daiv(self._platform_comment, self._client.current_user)

    @cached_property
    def _platform_comment(self) -> PlatformNote | None:
        repo_id, number, comment_id = self.repository.full_name, self.pull_request.number, self.comment.id
        return self._read_comment(
            lambda: self._client.get_merge_request_note(repo_id, number, comment_id, on_diff=True), comment_id
        )

    async def process_callback(self):
        if (platform_comment := self._platform_comment) is None:
            return
        comment = Mention(
            note_id=self.comment.id,
            comment_id=str(self.comment.in_reply_to_id or self.comment.id),
            body=platform_comment.body,
            web_url=self.comment.html_url,
            on_diff=True,
            location=self.comment.location,
        )
        if not self._mentions_daiv:
            await dispatch_mr_comment(
                client=self._client,
                repo_id=self.repository.full_name,
                merge_request_iid=self.pull_request.number,
                title=self.pull_request.title,
                author=_author(platform_comment.author),
                comment=comment,
            )
            return
        await dispatch_mr_comment_run(
            client=self._client,
            repo_id=self.repository.full_name,
            merge_request_iid=self.pull_request.number,
            ref=self.pull_request.head.ref,
            title=self.pull_request.title,
            use_max=has_max_label([label.name for label in self.pull_request.labels]),
            author=_author(platform_comment.author),
            mention=comment,
        )


class PullRequestCallback(GitHubCallback):
    """
    GitHub Pull Request Webhook: the pull request the session page caches for its branch, merge metrics for merges
    into the default branch, and the merge, close, reopen and draft toggle of a pull request a session owns.
    """

    action: str
    pull_request: PullRequest
    sender: User | None = None
    comment: None = None
    """A ``pull_request_review_comment`` payload has a ``comment``; requiring none keeps it from parsing as this."""

    def accept_callback(self) -> bool:
        """
        Accept an open, an edit, a close (merged or not), a reopen, a draft toggle or a push; ``process_callback``
        decides what each one concerns.
        """
        return self.action in (
            "opened",
            "edited",
            "closed",
            "reopened",
            "converted_to_draft",
            "ready_for_review",
            "synchronize",
        )

    async def process_callback(self):
        """
        Forget the pull request cached for its head branch, which is all an open or an edit concerns. Then record merge
        metrics for a merge into the default branch, settle the submodules DAIV published on the pull request, tell the
        session owning it, and archive every session that worked on a merged one.
        """
        repo_id, number = self.repository.full_name, self.pull_request.number
        await aforget_merge_request(repo_id, self.pull_request.head.ref)
        if self.action in ("opened", "edited"):
            return
        if self._merged_into_default_branch:
            await self._record_merge_metrics()
        by_username = self.sender.username if self.sender is not None else ""
        if self.action in ("converted_to_draft", "ready_for_review", "synchronize"):
            await Ownerships(repo_id).aset_draft(number, draft=self.pull_request.draft)
            return
        if self.action == "reopened":
            await Ownerships(repo_id).areopen(number, by_username=by_username, draft=self.pull_request.draft)
            return
        if self.pull_request.merged:
            await SubmoduleMerges(repo_id, number).amark_merged()
        else:
            await SubmoduleMerges(repo_id, number).aclose()
        await Ownerships(repo_id).aclose(
            number, merged=self.pull_request.merged, by_username=by_username, target_branch=self.pull_request.base.ref
        )
        if self.pull_request.merged:
            await MergeArchive(repo_id, number).aarchive()

    @property
    def _merged_into_default_branch(self) -> bool:
        return (
            self.action == "closed"
            and self.pull_request.merged
            and self.pull_request.base.ref == self.repository.default_branch
        )

    async def _record_merge_metrics(self):
        from codebase.tasks import record_merge_metrics_task

        await record_merge_metrics_task.aenqueue(
            repo_id=self.repository.full_name,
            merge_request_iid=self.pull_request.number,
            title=self.pull_request.title,
            source_branch=self.pull_request.head.ref,
            target_branch=self.pull_request.base.ref,
            merged_at=self.pull_request.merged_at or "",
            platform="github",
        )


class PushCallback(GitHubCallback):
    """
    GitHub Push Webhook: a push to the default branch invalidates the repository configuration cache, and a push to
    the branch of a pull request a session owns is weighed for that session.
    """

    ref: str
    before: str = ""
    after: str = ""
    deleted: bool = False
    pusher: Pusher | None = None
    commits: list[dict] = Field(default_factory=list)

    def accept_callback(self) -> bool:
        """
        Accept a push to a branch; a tag push concerns neither the configuration nor a pull request.
        """
        return self.ref.startswith("refs/heads/")

    async def process_callback(self):
        branch = self.ref.removeprefix("refs/heads/")
        if branch == self.repository.default_branch:
            RepositoryConfig.invalidate_cache(self.repository.full_name)
        elif not self.deleted and self.after:
            await Ownerships(self.repository.full_name).aschedule_push_classification(
                branch=branch,
                before=self.before,
                after=self.after,
                pusher_username=self.pusher.name if self.pusher is not None else "",
                commit_count=len(self.commits),
            )


class WorkflowRunCallback(GitHubCallback):
    """
    GitHub Actions workflow_run webhook for babysitting CI on pull requests DAIV published.
    """

    action: str
    workflow_run: WorkflowRun

    def accept_callback(self) -> bool:
        """Accept finished workflow runs, whatever the watch switches say: with the watch off a result is still
        remembered, and the evaluation reads the switches to keep it from waking anyone.

        Deliberately does not reject runs DAIV's own push triggered — that is the normal case.
        Translating the conclusion puts both platforms on the judge's one vocabulary.
        """
        return (
            self.action == "completed"
            and github_conclusion_to_status(self.workflow_run.conclusion) in JUDGEABLE_PIPELINE_STATUSES
        )

    async def process_callback(self):
        await PipelineWatch(self.repository.full_name).arequest_evaluation(
            ref=self.workflow_run.head_branch, pipeline_id=self.workflow_run.id
        )
