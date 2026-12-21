from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from textwrap import dedent
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, urlencode

from django.template.loader import render_to_string
from django.utils.translation import gettext as _

from asgiref.sync import sync_to_async
from git import GitCommandError

from accounts.utils import PlatformIdentity, aget_platform_identity
from automation.agent.git_state import RepoPublish
from automation.agent.publish_errors import PushRejectedError, publish_error_kind
from automation.agent.references import (
    PLATFORM_ISSUE_PROVIDERS,
    render_agent_context,
    render_commit_trailers,
    render_references_block,
)
from automation.agent.utils import build_langsmith_config, repo_relative_text
from automation.agent.verification.outcome import VerificationReport
from automation.agent.workspace.git_manager import KeptOut, KeptOutSubmodule, PublishScope
from codebase.base import GitPlatform, MergeRequest, MergeRequestDiffStats, Scope, TriggeredPipeline
from codebase.clients.base import aget_open_merge_request
from codebase.exceptions import MergeRequestBranchNotVisibleError, PipelineRefusedError
from codebase.utils import diff_line_stats, redact_diff_content
from core.constants import BOT_AUTO_LABEL, BOT_LABEL, BOT_NAME
from core.site_settings import site_settings

from .diff_to_metadata.graph import create_diff_to_metadata_graph
from .diff_to_metadata.prompts import sanitize_agent_report

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from automation.agent.agent_settings import AgentSettings
    from automation.agent.context import RepoHandle, RuntimeCtx, SubmoduleRole
    from automation.agent.session_links import SessionLinks
    from automation.agent.verification.outcome import VerificationOutcome
    from automation.agent.workspace.base import PublishWorkspace, Workspace
    from automation.agent.workspace.git_manager import GitManager, PendingMerge


logger = logging.getLogger("daiv.tools")

# Git trailer token carrying the producing session's URL. A wire format read by `git log`
# and `git interpret-trailers`, so it stays a literal rather than deriving from BOT_NAME.
SESSION_TRAILER = "DAIV-Session"

# A trailer line ("Token: value") or its folded continuation (leading whitespace).
_TRAILER_LINE_RE = re.compile(r"[A-Za-z0-9-]+:\s|\s+\S")


class UnresolvedMergeConflictsError(RuntimeError):
    """The agent's merge still has conflict markers, so the publisher commits and pushes nothing."""

    def __init__(self, paths: Sequence[str]):
        self.paths = tuple(paths)
        super().__init__(
            f"The merge still has conflict markers in {', '.join(paths)}; nothing was committed or pushed. "
            "The merge stays in progress in the run's workspace."
        )


class ForkMergeRequestError(RuntimeError):
    """The run is on a merge request from a fork, so the publisher commits and pushes nothing (SEC-02)."""

    def __init__(self, merge_request: MergeRequest):
        self.merge_request = merge_request
        super().__init__(
            f"Merge request !{merge_request.merge_request_id} of {merge_request.repo_id} comes from a fork; "
            "nothing was committed or pushed."
        )


def run_base_branch(ctx: RuntimeCtx) -> str:
    """The branch a publish with no MR bases its diff on and targets a fresh MR at.

    The clone's recorded branch, not ``ctx.repo.ref``, which can be a tag. A tag or commit ref detaches HEAD and names
    no branch, so the default branch stands in: the recorded sha is not a usable diff base or MR target. A submodule
    targets the branch its checkout settled (research R17), even on a working branch whose merge request merged or
    closed.
    """
    if ctx.repo.submodule is not None:
        return ctx.repo.submodule.target_branch
    if ctx.repo.head_detached:
        return cast("str", ctx.config.default_branch)
    return ctx.repo.current_ref


def append_trailer(commit_message: str, trailer: str) -> str:
    """Append ``trailer`` to ``commit_message``, joining a trailer block it already ends with.

    git only parses the *last* paragraph for trailers, so opening a new one would strip any
    ``Co-authored-by``/``Closes`` lines already there of their trailer status.
    """
    body = commit_message.rstrip()
    _, blank_line, last_paragraph = body.rpartition("\n\n")
    joins_block = blank_line and all(_TRAILER_LINE_RE.match(line) for line in last_paragraph.splitlines())
    return f"{body}{'\n' if joins_block else '\n\n'}{trailer}"


@dataclass(frozen=True)
class PublishOutcome:
    """Result of a publish attempt.

    ``published`` is True when this turn committed/pushed/created/updated; False when there was
    nothing new (no changes at all, or a clean tree already on its MR). ``merge_request`` is the MR
    to surface in state (``None`` only when there was nothing at all). ``protected_branch_fallback_source``
    is the original MR's source branch when publish fell back to a fresh MR because that branch was
    protected on the remote (``None`` otherwise); consumed by managers to bundle a notice into the reply.
    """

    merge_request: MergeRequest | None
    published: bool
    created_merge_request: bool = False
    protected_branch_fallback_source: str | None = None
    pushed_sha: str = ""
    """The commit this publish pushed, read after the push; empty when nothing was pushed or HEAD could not be read.
    The CI watch tells DAIV's own commits from everyone else's by it."""
    diff_stats: MergeRequestDiffStats | None = None
    """Lines added/removed and files touched by the run's work, for the composer's ``+x −y``
    pill. ``None`` only when no publish was attempted; a publish that found nothing reports
    zeros, because the pill has to be able to go back down.

    Counted from ``status_snapshot``'s diff — the merge-base delta for the very branch the
    MR is built from, so it already *is* what the MR page shows, computed for free from a
    string that is in memory anyway. Asking the platform instead reads worse on both
    counts: GitLab has no aggregate endpoint and downloads the whole MR diff to add it up
    (truncating it past a size cap), and a freshly-created MR whose diff is still being
    prepared answers zero."""
    kept_out: KeptOut | None = None
    """What the publish left out of its commit, each read-only submodule with its block; ``None`` when no publish was
    attempted. A submodule DAIV publishes on its own is not in it: its publish reports it."""
    recorded: Mapping[str, str] = field(default_factory=dict)
    """The submodule commits this publish's commit records, or the parent already recorded, by child path."""
    remote_head: str = ""
    """The commit ``HEAD`` is at once the remote holds it: the one this publish pushed, or the one its merge request's
    branch already held; ``""`` otherwise. A submodule's parent records it."""


def annotate_kept_out(kept_out: KeptOut, handle: RepoHandle) -> KeptOut:
    """``kept_out`` of ``handle``'s publish as the person reads it: each read-only child with the reason it is
    read-only, and without the children DAIV publishes on their own, whose publish reports their changes. A child
    added, removed or moved by the remote stays."""
    if not kept_out.submodules:
        return kept_out
    children = {handle.child_path(child): child for child in handle.direct_submodules}
    submodules = []
    for entry in kept_out.submodules:
        child = children.get(entry.path)
        role = child.submodule if child is not None else None
        if role is not None and role.publish_block is None and not (entry.added or entry.removed or entry.remote_moved):
            continue
        submodules.append(replace(entry, block=role.publish_block) if role is not None else entry)
    return KeptOut(lfs_paths=kept_out.lfs_paths, submodules=tuple(submodules))


class GitChangePublisher:
    """
    Publisher for changes made by the agent to the Git repository.

    ``session_links`` is what a publish puts in the commit and the merge request, unless ``settings`` turn the links
    off; ``None`` when the run has no session to link.
    """

    def __init__(
        self,
        ctx: RuntimeCtx,
        workspace: PublishWorkspace,
        *,
        settings: AgentSettings,
        session_links: SessionLinks | None,
    ):
        self.ctx = ctx
        self.workspace = workspace
        self.settings = settings
        self.client = ctx.repo.client
        self.session_links = session_links

    async def publish(
        self,
        *,
        merge_request: MergeRequest | None = None,
        skip_ci: bool = False,
        as_draft: bool = False,
        agent_summary: str | None = None,
        verification: VerificationOutcome | None = None,
        scope: PublishScope | None = None,
    ) -> PublishOutcome:
        """
        Daiv-direct publish: ensure the run's changes reach a merge request.

        ``scope`` (the repository's ``.daiv.yml`` ``checkout`` by default) keeps submodules and LFS-tracked paths out
        of the commit, and names the submodule commits it records; what it kept out comes back as ``kept_out``.

        Computes one ``status_snapshot`` and decides whether anything is new (folding the former
        ``GitMiddleware._is_unpublished`` gate): a clean tree whose work is already on its MR — or no
        changes at all — short-circuits without an LLM metadata call or a no-op push. Otherwise
        commits any uncommitted work (LLM-generated message), pushes, and opens/updates the MR.

        A merge the agent left pending (``git merge --no-commit``) is committed as a merge commit with git's merge
        subject; one whose files still hold conflict markers raises ``UnresolvedMergeConflictsError`` before anything
        is committed.

        ``verification``'s report goes into a new merge request's description, and replaces the one DAIV wrote into an
        existing merge request's description.

        Changes on a run whose merge request comes from a fork (``merge_request``'s, or the run's own for a submodule's
        or another repository's publish) raise ``ForkMergeRequestError`` before anything is committed: no push to the
        fork's branch name in this repository, and no fresh merge request in its place.
        """
        fork = next((mr for mr in (merge_request, self.ctx.merge_request) if mr is not None and mr.from_fork), None)
        protected_branch_fallback_source: str | None = None
        if scope is None:
            scope = PublishScope.from_config(self.ctx.config.checkout)
        if scope.record:
            scope = replace(scope, pinned=_pinned_children(self.ctx.repo, scope.record))
        default_branch = cast("str", self.ctx.config.default_branch)
        # The MR's real target, so a branch stacked off a release branch diffs against the release
        # branch. With no MR, the branch the run started from — which is what the fresh MR targets.
        base_branch = (
            merge_request.target_branch
            if merge_request is not None and merge_request.target_branch
            else run_base_branch(self.ctx)
        )

        git_manager = await self.workspace.authenticated_git()

        pending_merge = await git_manager.pending_merge()
        if pending_merge is not None and pending_merge.conflicted_paths:
            raise UnresolvedMergeConflictsError(pending_merge.conflicted_paths)

        snapshot = await git_manager.status_snapshot(
            base_branch=base_branch,
            mr_source_branch=merge_request.working_branch if merge_request is not None else None,
            merge_head=pending_merge.head if pending_merge is not None else None,
            scope=scope,
        )
        if scope.record:
            scope = replace(scope, record=snapshot.record)
        remote_head = snapshot.head if merge_request is not None and not snapshot.has_unpushed else ""
        # A merge that leaves the tree as it was still needs its commit, to record the merged parent.
        dirty = snapshot.dirty or pending_merge is not None
        kept_out = annotate_kept_out(snapshot.kept_out, self.ctx.repo)

        # Above the empty-diff return, not below it: see ``PublishOutcome.diff_stats``.
        diff_stats = diff_line_stats(snapshot.diff)

        if not dirty and not snapshot.diff.strip():
            logger.info("No changes to publish.")
            return PublishOutcome(
                merge_request=None,
                published=False,
                diff_stats=diff_stats,
                kept_out=kept_out,
                recorded=scope.record,
                remote_head=remote_head,
            )

        if fork is not None:
            raise ForkMergeRequestError(fork)

        if not dirty and merge_request is not None and not snapshot.has_unpushed:
            logger.info("Changes already on MR !%s; nothing new.", merge_request.merge_request_id)
            return PublishOutcome(
                merge_request=merge_request,
                published=False,
                diff_stats=diff_stats,
                kept_out=kept_out,
                recorded=scope.record,
                remote_head=remote_head,
            )

        fallback_from_mr: MergeRequest | None = None
        if merge_request is not None and await sync_to_async(self.client.is_branch_protected)(
            self.ctx.repository.slug, merge_request.source_branch
        ):
            logger.warning(
                "Source branch '%s' of MR !%s is protected; opening a new MR with a fresh branch instead.",
                merge_request.source_branch,
                merge_request.merge_request_id,
            )
            fallback_from_mr = merge_request
            protected_branch_fallback_source = merge_request.source_branch
            merge_request = None

        if merge_request is None and not snapshot.diff.strip():
            logger.info("No changes to open a merge request with.")
            return PublishOutcome(
                merge_request=None,
                published=False,
                diff_stats=diff_stats,
                kept_out=kept_out,
                recorded=scope.record,
                remote_head=remote_head,
            )

        links = self.session_links if self.settings.features.session_link else None

        pr_metadata_diff = snapshot.diff if merge_request is None else None
        commit_message_diff = snapshot.uncommitted_diff if dirty and pending_merge is None else None
        changes_metadata = (
            await self._diff_to_metadata(
                pr_metadata_diff=pr_metadata_diff, commit_message_diff=commit_message_diff, agent_summary=agent_summary
            )
            if pr_metadata_diff or commit_message_diff is not None
            else {}
        )

        # An ephemeral-token push's pipeline can't read private cross-project CI includes; the capability is False on
        # platforms without such tokens, and an explicit skip_ci leaves nothing to suppress.
        bot_pipeline_at_risk = not skip_ci and await sync_to_async(self.client.push_uses_ephemeral_token)(
            self.ctx.repository
        )
        ci_config_file = await self._ci_config_file() if bot_pipeline_at_risk else None

        ci_config_in_head: bool | None = None
        if dirty:
            commit_message = (
                self._merge_commit_message(pending_merge)
                if pending_merge is not None
                else changes_metadata["commit_message"].commit_message
            )
            if skip_ci:
                commit_message = f"[skip ci] {commit_message}"
            commit = await git_manager.commit_all(
                self._with_trailers(commit_message, links),
                keep_out=snapshot.kept_out.paths,
                record=scope.record if scope.submodules else None,
                merging=pending_merge is not None,
                probe_path=ci_config_file,
            )
            if not commit.committed and not (merge_request is not None and snapshot.has_unpushed):
                logger.info("Nothing to publish once the changes the publish keeps out were left out.")
                return PublishOutcome(
                    merge_request=merge_request,
                    published=False,
                    diff_stats=diff_stats,
                    kept_out=kept_out,
                    recorded=scope.record,
                    remote_head=remote_head,
                )
            ci_config_in_head = commit.has_probe_path
        elif ci_config_file is not None:
            ci_config_in_head = await self._ci_config_in_head(git_manager, ci_config_file)

        if merge_request is None:
            branch_name = git_manager.unique_branch_name(
                changes_metadata["pr_metadata"].branch, snapshot.remote_branches
            )
        else:
            branch_name = merge_request.source_branch

        # None is CI from outside the repository or an unanswered lookup: both keep the heal.
        suppress_bot_pipeline = bot_pipeline_at_risk and ci_config_in_head is not False
        # Only an existing MR's source branch may have advanced under the run (a dependabot
        # force-push, or a concurrent push) — integrate + retry there so the work isn't lost.
        # A fresh, unique branch can't, so leave integration off for new MRs.
        try:
            await git_manager.push_head_to(
                branch_name,
                integrate_on_reject=merge_request is not None,
                skip_ci=suppress_bot_pipeline,
                scope=scope,
                from_detached=self.ctx.repo.head_detached,
            )
        except GitCommandError as exc:
            raise PushRejectedError(str(exc)) from exc
        recorded = {path: sha for path, sha in scope.record.items() if path not in git_manager.remote_moved}
        if git_manager.remote_moved:
            kept_out = replace(
                kept_out,
                submodules=(
                    *kept_out.submodules,
                    *(KeptOutSubmodule(path=path, remote_moved=True) for path in git_manager.remote_moved),
                ),
            )
        # Read after the push: an integrate-on-reject rebase or merge moves HEAD, and both the heal below and the CI
        # watch need the sha that actually landed on the remote.
        pushed_sha = ""
        try:
            pushed_sha = await git_manager.head_sha()
        except Exception:
            # The branch is already pushed: raising here would orphan it and discard the agent's reply over a sha the
            # heal and the watch can degrade without.
            logger.exception("Could not read HEAD after pushing '%s'; the CI heal and watch can't use it", branch_name)

        logger.info("Published changes to branch: '%s' [skip_ci: %s]", branch_name, skip_ci)

        created_merge_request = False
        if merge_request is None:
            try:
                merge_request = await self._create_merge_request(
                    branch_name,
                    changes_metadata["pr_metadata"].title,
                    changes_metadata["pr_metadata"].description,
                    target_branch=self._live_target_branch(base_branch, snapshot.remote_branches, default_branch),
                    as_draft=as_draft,
                    fallback_from_mr=fallback_from_mr,
                    session_links=links,
                    verification=verification,
                )
            except MergeRequestBranchNotVisibleError:
                # Branch is pushed but GitLab won't open the MR yet; failing here would orphan the work
                # and discard the agent's reply, so report a partial publish (MR pending) and log loudly.
                # On the heal path the push was skip-ci'd with no MR yet to trigger against, so name the
                # suppressed pipeline in the log — the branch has no CI until the MR is created.
                pipeline_note = (
                    " The push skipped CI and no pipeline was triggered; CI will not run until the MR exists."
                    if suppress_bot_pipeline
                    else ""
                )
                logger.error(
                    "Pushed branch '%s' but GitLab did not make it visible for MR creation within the retry "
                    "budget; reporting a partial publish (MR pending).%s",
                    branch_name,
                    pipeline_note,
                )
                return PublishOutcome(
                    merge_request=None,
                    published=True,
                    protected_branch_fallback_source=protected_branch_fallback_source,
                    pushed_sha=pushed_sha,
                    diff_stats=diff_stats,
                    kept_out=kept_out,
                    recorded=recorded,
                    remote_head=pushed_sha,
                )
            created_merge_request = True
            logger.info(
                "Created merge request: %s [merge_request_id: %s, draft: %r]",
                merge_request.web_url,
                merge_request.merge_request_id,
                merge_request.draft,
            )
            await self._suggest_context_file(merge_request)
        elif merge_request.draft and as_draft is False and await self._opened_by_daiv(merge_request):
            merge_request = await sync_to_async(self.client.update_merge_request)(
                merge_request.repo_id, merge_request.merge_request_id, as_draft=as_draft
            )
            logger.info(
                "Updated merge request: %s [merge_request_id: %s, draft: %r]",
                merge_request.web_url,
                merge_request.merge_request_id,
                merge_request.draft,
            )
        if suppress_bot_pipeline:
            await self._trigger_bot_user_pipeline(merge_request, pushed_sha or None, branch_only=created_merge_request)
        if verification is not None and not created_merge_request:
            await self._refresh_verification_report(merge_request, verification)

        return PublishOutcome(
            merge_request=merge_request,
            published=True,
            created_merge_request=created_merge_request,
            protected_branch_fallback_source=protected_branch_fallback_source,
            pushed_sha=pushed_sha,
            diff_stats=diff_stats,
            kept_out=kept_out,
            recorded=recorded,
            remote_head=pushed_sha,
        )

    async def _opened_by_daiv(self, merge_request: MergeRequest) -> bool:
        """
        Whether DAIV opened the merge request, by user id: GitHub names the bot by its app slug but
        authors its pull requests as ``<slug>[bot]``.
        """
        bot = await sync_to_async(lambda: self.client.current_user)()
        return merge_request.author.id == bot.id

    def _merge_commit_message(self, merge: PendingMerge) -> str:
        """git's subject for the merge, then the files it left conflicted, which the agent resolved."""
        subject = merge.commit_subject(None if self.ctx.repo.head_detached else self.ctx.repo.current_ref)
        if not merge.unmerged_paths:
            return subject
        logger.info("Committing a merge of %s that conflicted in %s", merge.head, ", ".join(merge.unmerged_paths))
        return "\n".join([subject, "", "Conflicts:", *(f"\t{path}" for path in merge.unmerged_paths)])

    @staticmethod
    def _live_target_branch(base_branch: str, remote_branches: list[str], default_branch: str) -> str:
        """``base_branch`` if it is still a live remote head, else ``default_branch``.

        A run can outlive its base branch (merged and auto-deleted while the agent works). Creating
        the MR against a branch the platform no longer has answers 400/422, which ``publish`` does
        not catch — and the source branch is already pushed by then, so it would orphan the branch
        and discard the turn's reply. ``remote_branches`` is the publish's own ``ls-remote``, read
        before the metadata call and push, so this narrows the window rather than closing it.

        Only the target degrades: the diff stays on ``base_branch``, which is where the work forked
        and whose ``origin/`` tracking ref still resolves. Re-diffing against the default branch
        would sweep an abandoned base's whole delta into the diff the LLM narrates.
        """
        if base_branch in remote_branches:
            return base_branch
        logger.error(
            "Base branch '%s' is no longer a remote head; targeting the default branch '%s' instead. "
            "The merge request diff is still taken against '%s'.",
            base_branch,
            default_branch,
            base_branch,
        )
        return default_branch

    async def _ci_config_file(self) -> str | None:
        """The repository path of the project's CI config, or ``None`` when the heal must not hang on one: its CI may
        come from outside the repository, or the lookup failed. A commit without that file has no include the bot
        could fail to read, so its push keeps its own CI; a wrong "no CI" would push as the bot, whose pipeline
        fails on a private include."""
        try:
            return await sync_to_async(self.client.ci_config_file)(self.ctx.repository.slug)
        except Exception:
            logger.warning(
                "Could not read where %s keeps its CI config; suppressing and healing its pipeline anyway",
                self.ctx.repository.slug,
                exc_info=True,
            )
            return None

    async def _ci_config_in_head(self, git_manager: GitManager, config_file: str) -> bool | None:
        """Whether the local ``HEAD`` carries ``config_file``, or ``None`` when git cannot say."""
        try:
            return await git_manager.has_path(config_file)
        except Exception:
            logger.warning(
                "Could not tell whether %s's CI config %s is in the commit; suppressing and healing CI anyway",
                self.ctx.repository.slug,
                config_file,
                exc_info=True,
            )
            return None

    async def _trigger_bot_user_pipeline(
        self, merge_request: MergeRequest, pushed_sha: str | None, *, branch_only: bool = False
    ) -> None:
        """Create the MR's CI pipeline as the bot user (which can read private cross-project
        CI includes), used after a ``-o ci.skip`` push suppressed the token's bot's pipeline.

        On a push to an already-open merge request that push is the sole trigger, and ``ci.skip``
        suppresses its merge-request pipeline along with its branch one. Opening an MR triggers a
        merge-request pipeline of its own, as the MR's author, so a new MR (``branch_only``) gets
        only the branch pipeline its push would have run.

        ``pushed_sha`` is the commit the publish just pushed; the client waits for the platform to
        make it the MR's head before creating and answers whether it got there. A pipeline that
        cannot be confirmed to run on it blocks the MR just as a missing one does, only silently —
        so that case gets the same MR note. ``None`` means the sha could not be read at all, which
        leaves the pipeline unverified rather than wrong.

        Best-effort and never raises: this runs at turn-end publish, so a failure here must not sink
        the whole publish. Because the push was skip-ci'd, a failed trigger leaves the MR with no
        pipeline — surface that loudly (error log for Sentry) and visibly (an MR note), never
        silently. A refusal by the project's CI rules is not a failure (see
        :meth:`_create_bot_user_pipeline`). A single attempt per pipeline source only:
        creating one is a non-idempotent POST and python-gitlab may already retry transient errors,
        so we add no retry multiplier of our own.
        """
        try:
            triggered = await self._create_bot_user_pipeline(merge_request, pushed_sha, branch_only=branch_only)
            if triggered is None:
                return
            if pushed_sha is None:
                logger.warning(
                    "Triggered CI pipeline %s for MR !%s as the bot user, without a pushed commit to verify it against",
                    triggered.pipeline.id,
                    merge_request.merge_request_id,
                )
            elif not triggered.head_synced:
                # WARNING, not ERROR: the MR note below is what actually reaches whoever has to re-run the pipeline.
                logger.warning(
                    "CI pipeline %s for MR !%s as the bot user could not be confirmed to run on the pushed commit %s.",
                    triggered.pipeline.id,
                    merge_request.merge_request_id,
                    pushed_sha,
                )
                with site_settings.in_instance_default():
                    note = _(
                        "⚠️ DAIV started a CI pipeline, but could not confirm it runs on the latest commit (`%(sha)s`). "
                        "Please check it and re-run the pipeline manually if it does not."
                    ) % {"sha": pushed_sha[:8]}
                await self._note_pipeline_problem(merge_request, note)
            else:
                logger.info(
                    "Triggered CI pipeline %s for MR !%s as the bot user, on the pushed commit %s",
                    triggered.pipeline.id,
                    merge_request.merge_request_id,
                    pushed_sha,
                )
        except Exception:
            logger.exception(
                "Could not trigger the CI pipeline for MR !%s as the bot user; posting a note",
                merge_request.merge_request_id,
            )
            with site_settings.in_instance_default():
                note = _("⚠️ DAIV could not start the CI pipeline automatically. Please run it manually.")
            await self._note_pipeline_problem(merge_request, note)

    async def _create_bot_user_pipeline(
        self, merge_request: MergeRequest, pushed_sha: str | None, *, branch_only: bool
    ) -> TriggeredPipeline | None:
        """The MR's pipeline, or its source branch's when the project's CI rules refuse an MR one (or
        ``branch_only``): the skip-ci push suppressed both, and branch-only CI has no other. ``None`` when the rules
        refuse every pipeline asked for, so there is no CI to start. Any other failure raises."""
        if not branch_only:
            try:
                return await sync_to_async(self.client.trigger_merge_request_pipeline)(
                    merge_request.repo_id, merge_request.merge_request_id, expected_sha=pushed_sha
                )
            except PipelineRefusedError:
                logger.info(
                    "CI rules run no pipeline for MR !%s; creating one for its branch '%s' instead",
                    merge_request.merge_request_id,
                    merge_request.source_branch,
                )
        try:
            return await sync_to_async(self.client.trigger_branch_pipeline)(
                merge_request.repo_id, merge_request.source_branch, expected_sha=pushed_sha
            )
        except PipelineRefusedError:
            logger.info(
                "CI rules run no pipeline for branch '%s' of MR !%s; there is no branch pipeline to start",
                merge_request.source_branch,
                merge_request.merge_request_id,
            )
            return None

    async def _note_pipeline_problem(self, merge_request: MergeRequest, body: str) -> None:
        """Post the CI-heal failure note, swallowing a failure to post it — the caller is already
        degrading, and the log line it wrote is the durable signal."""
        try:
            await sync_to_async(self.client.create_merge_request_comment)(
                merge_request.repo_id, merge_request.merge_request_id, body
            )
        except Exception:
            logger.exception("Could not post the pipeline-failure note on MR !%s", merge_request.merge_request_id)

    async def _diff_to_metadata(
        self, commit_message_diff: str | None, pr_metadata_diff: str | None = None, agent_summary: str | None = None
    ) -> dict[str, Any]:
        """
        Get the PR metadata from the diff.

        Args:
            ctx: The runtime context.
            commit_message_diff: The diff of the commit message. If None, the commit message will not be computed.
            pr_metadata_diff: The diff of the PR metadata. If None, the PR metadata will not be computed.
            agent_summary: The agent's closing summary — a test that could not run, work left
                unfinished. Reaches the PR-metadata prompt only; the commit-message template
                declares no slot for it, so a one-line subject cannot pick up a caveat.

        Returns:
            The pull request metadata and commit message.
        """

        input_data: dict[str, str] = {}
        if commit_message_diff is not None:
            input_data["commit_message_diff"] = redact_diff_content(
                commit_message_diff, self.ctx.config.omit_content_patterns
            )
        context_parts: list[str] = []
        if self.ctx.scope == Scope.ISSUE:
            context_parts.append(
                dedent(
                    """\
                    This changes were made to address the following issue:

                    Issue ID: {issue.iid}
                    Issue title: {issue.title}
                    Issue description: {issue.description}
                    """
                ).format(issue=self.ctx.issue)
            )
        if refs_context := render_agent_context(self.ctx.references):
            context_parts.append(refs_context)
        if context_parts:
            input_data["extra_context"] = "\n\n".join(context_parts)
        # Its own key, not `extra_context`: that one is handed to the commit-message agent too.
        if agent_summary and pr_metadata_diff:
            input_data["agent_report"] = sanitize_agent_report(agent_summary)

        if pr_metadata_diff:
            input_data["pr_metadata_diff"] = redact_diff_content(
                pr_metadata_diff, self.ctx.config.omit_content_patterns
            )

        changes_metadata_graph = create_diff_to_metadata_graph(
            model_names=self.settings.diff_to_metadata.names,
            ctx=self.ctx,
            backend=self.workspace.backend,
            include_pr_metadata=bool(pr_metadata_diff),
            include_commit_message=commit_message_diff is not None,
            repo_path=self.workspace.repo_path,
        )
        config = build_langsmith_config(
            self.ctx, trigger="diff_to_metadata", model=self.settings.diff_to_metadata.names[0]
        )
        result = await changes_metadata_graph.ainvoke(input_data, config=config)
        if result and ("pr_metadata" in result or "commit_message" in result):
            return result

        raise ValueError("Failed to get PR metadata from the diff.")

    async def _create_merge_request(
        self,
        branch_name: str,
        title: str,
        description: str,
        *,
        target_branch: str,
        as_draft: bool = False,
        fallback_from_mr: MergeRequest | None = None,
        session_links: SessionLinks | None = None,
        verification: VerificationOutcome | None = None,
    ) -> MergeRequest:
        """
        Update or create the merge request.

        Args:
            branch_name: The branch name.
            title: The title of the merge request.
            description: The description of the merge request.
            target_branch: The branch to merge into, resolved by ``publish`` from the same base it
                took the diff against so the two cannot disagree.
            as_draft: Whether to create the merge request as a draft.
            fallback_from_mr: The original MR whose protected source branch forced this fresh MR;
                the description back-links to it so reviewers can trace the relationship.
            session_links: The session links; the description links to the session's merge request page.
            verification: The run's verification outcome, reported below the description; ``None`` for none.

        Returns:
            The merge request.
        """
        assignee_id = await self._resolve_assignee_id()
        with site_settings.in_instance_default():
            report = VerificationReport(verification, new_merge_request=True).markdown() if verification else None
            full_description = render_to_string(
                "automation/issue_merge_request.txt",
                {
                    "description": repo_relative_text(description, repo_path=self.workspace.repo_path),
                    "verification_report": (
                        repo_relative_text(VerificationReport.section(report), repo_path=self.workspace.repo_path)
                        if report
                        else None
                    ),
                    "references_block": render_references_block(
                        self.ctx.references, repo_slug=self.ctx.repository.slug
                    ),
                    "bot_name": BOT_NAME,
                    "bot_username": self.ctx.bot_username,
                    "is_gitlab": self.ctx.git_platform == GitPlatform.GITLAB,
                    "fallback_from_mr": fallback_from_mr,
                    "session_url": session_links.merge_request if session_links else None,
                },
            )

        return await sync_to_async(self.client.update_or_create_merge_request)(
            repo_id=self.ctx.repository.slug,
            source_branch=branch_name,
            target_branch=target_branch,
            labels=[BOT_LABEL],
            title=repo_relative_text(title, repo_path=self.workspace.repo_path),
            assignee_id=assignee_id,
            as_draft=as_draft,
            description=full_description,
        )

    async def _refresh_verification_report(
        self, merge_request: MergeRequest, verification: VerificationOutcome
    ) -> None:
        """Replace the verification report DAIV wrote into ``merge_request``'s description with this run's. Logged, not
        raised, on failure: the changes are already pushed. Neither platform offers a conditional update, so an edit a
        person makes between the read and the write is lost, as with the related merge requests block."""
        with site_settings.in_instance_default():
            report = VerificationReport(verification, new_merge_request=False).markdown()
        if report is None:
            return
        try:
            current = await sync_to_async(self.client.get_merge_request)(
                merge_request.repo_id, merge_request.merge_request_id
            )
            current_description = current.description or ""
            description = VerificationReport.replace_section(
                current_description, repo_relative_text(report, repo_path=self.workspace.repo_path)
            )
            if description != current_description:
                await sync_to_async(self.client.update_merge_request)(
                    merge_request.repo_id, merge_request.merge_request_id, description=description
                )
        except Exception:
            logger.exception("Could not update the verification report on MR !%s", merge_request.merge_request_id)

    async def _resolve_assignee_id(self) -> str | int | None:
        """The new merge request's assignee, in the shape its platform wants.

        An issue-scoped run names the issue's assignee (else its author); any other run names the
        DAIV user who triggered it, through their OAuth link. GitLab assigns by numeric user id and
        GitHub by login, so an identity missing the half its platform wants is dropped rather than
        sent as a bad assignee — logged at ERROR, since the OAuth payloads always carry both. An
        unlinked user, and the webhooks that carry neither, leave the MR unassigned as before.
        """
        if self.ctx.issue:
            assignee = self.ctx.issue.assignee or self.ctx.issue.author
            identity = PlatformIdentity(uid=assignee.id, username=assignee.username)
        elif self.ctx.acting_user_id is None:
            return None
        else:
            identity = await aget_platform_identity(user_id=self.ctx.acting_user_id, provider=self.ctx.git_platform)
            if identity is None:
                # Neutral: aget_platform_identity returns None for an unlinked user and for a
                # failed read alike, and logs the latter itself.
                logger.info(
                    "No %s assignee resolved for the acting user (id=%s); leaving the merge request unassigned.",
                    self.ctx.git_platform.value,
                    self.ctx.acting_user_id,
                )
                return None

        is_gitlab = self.ctx.git_platform == GitPlatform.GITLAB
        assignee_id = identity.uid if is_gitlab else identity.username
        if assignee_id is None:
            logger.error(
                "The %s identity %r for user id=%s has no %s to assign by; leaving the merge request unassigned.",
                self.ctx.git_platform.value,
                identity,
                self.ctx.acting_user_id,
                "numeric user id" if is_gitlab else "login",
            )
        return assignee_id

    def _with_trailers(self, commit_message: str, session_links: SessionLinks | None) -> str:
        """Append reference trailers and the session trailer to ``commit_message``.

        Reference lines come first so the session trailer — the only line needing git-trailer
        semantics — always ends up in the final paragraph.
        """
        message = commit_message
        for line in render_commit_trailers(self.ctx.references):
            message = append_trailer(message, line)
        if session_links:
            message = append_trailer(message, f"{SESSION_TRAILER}: {session_links.detail}")
        return message

    async def _suggest_context_file(self, merge_request: MergeRequest) -> None:
        if not self.settings.features.suggest_context_file:
            return

        context_file_name = self.ctx.config.context_file_name
        if not context_file_name:
            return

        try:
            existing = await sync_to_async(self.client.get_repository_file)(
                self.ctx.repository.slug, context_file_name, ref=cast("str", self.ctx.config.default_branch)
            )
            if existing is not None:
                return

            context = {
                "context_file_name": context_file_name,
                "bot_name": BOT_NAME,
                "issue_url": self._build_issue_creation_url(context_file_name),
            }
            with site_settings.in_instance_default():
                comment_body = render_to_string("automation/suggest_context_file.txt", context)
            await sync_to_async(self.client.create_merge_request_comment)(
                self.ctx.repository.slug, merge_request.merge_request_id, comment_body
            )
            logger.info(
                "Suggested %s for %s MR #%s",
                context_file_name,
                self.ctx.repository.slug,
                merge_request.merge_request_id,
            )
        except UnicodeDecodeError:
            return  # The file exists; it just isn't UTF-8 text.
        except Exception:
            logger.warning(
                "Failed to suggest %s for %s MR #%s",
                context_file_name,
                self.ctx.repository.slug,
                merge_request.merge_request_id,
                exc_info=True,
            )

    def _build_issue_creation_url(self, context_file_name: str) -> str:
        """
        Build a platform-specific URL that pre-fills the new-issue form.
        The issue body is kept minimal so the /init skill handles the details.
        """
        title = f"Add `{context_file_name}` to the repository"
        body = f"Create an `{context_file_name}` file for this repository."

        html_url = self.ctx.repository.html_url

        if self.ctx.git_platform == GitPlatform.GITLAB:
            params = urlencode(
                {"issue[title]": title, "issue[description]": f"{body}\n\n/label ~{BOT_AUTO_LABEL}\n"}, quote_via=quote
            )
            return f"{html_url}/-/issues/new?{params}"

        params = urlencode({"title": title, "body": body, "labels": BOT_AUTO_LABEL}, quote_via=quote)
        return f"{html_url}/issues/new?{params}"


async def apublish_extra_repos(
    ctx: RuntimeCtx,
    workspace: Workspace,
    *,
    settings: AgentSettings,
    session_links: SessionLinks | None,
    skip_ci: bool = False,
    recovering: bool = False,
) -> list[RepoPublish]:
    """Publish each of ``ctx``'s extra repositories to its own branch and merge request, one after the other, each
    after its submodules (:func:`apublish_submodules`), which it then records.

    Each goes through its own views of ``ctx`` and ``workspace``, onto the open merge request of the branch its clone is
    on. A repository that fails is recorded on its :class:`RepoPublish` and never raised, so it cannot stop the others
    or the main repository. ``recovering`` is draft recovery: a new merge request opens as a draft, and a draft one
    stays a draft. The agent's closing summary is left out: it covers the whole turn, not this repository. The
    returned list holds each repository's submodule publishes before its own.
    """
    publishes: list[RepoPublish] = []
    for handle in ctx.extra_repos:
        submodule_publishes, record = await apublish_submodules(
            ctx,
            workspace,
            handle,
            settings=settings,
            session_links=session_links,
            skip_ci=skip_ci,
            recovering=recovering,
        )
        publish, outcome = await _apublish_repo(
            ctx,
            handle,
            workspace,
            scope=PublishScope.from_config(handle.config.checkout, record=record),
            settings=settings,
            session_links=session_links,
            skip_ci=skip_ci,
            recovering=recovering,
        )
        publishes += mark_recorded(submodule_publishes, outcome.recorded if outcome is not None else {})
        publishes.append(publish)
    return publishes


async def apublish_submodules(
    ctx: RuntimeCtx,
    workspace: Workspace,
    handle: RepoHandle,
    *,
    settings: AgentSettings,
    session_links: SessionLinks | None,
    skip_ci: bool = False,
    recovering: bool = False,
) -> tuple[list[RepoPublish], dict[str, str]]:
    """Publish the submodules of ``handle`` (the main or an extra repository) that DAIV publishes, deepest first, each
    recording its own published children (research R16).

    Each child's commit is the one its publish pushed, the one its merge request's branch already held when it had
    nothing new to push (an earlier turn's push its parent never recorded), or the merged commit a pin records (R21); a
    pinned child is not published and gets an entry with ``published`` false. A child's ``recorded_sha`` is set once its
    submodule parent's publish recorded it.
    A failed publish is recorded on its entry and never raised: it stops neither the others nor its parent, whose
    gitlink then stays as it was. Returns every entry, deepest first, and the record map of ``handle``'s direct
    children, which ``handle``'s own publish takes; whoever publishes ``handle`` marks those entries recorded.
    """
    if not handle.submodules:
        return [], {}
    scope_base = PublishScope.from_config(handle.config.checkout)
    commits: dict[str, str] = {}
    entries: dict[str, RepoPublish] = {}
    parents = {cast("SubmoduleRole", sub.submodule).path: sub for sub in handle.submodules}

    def parent_repo_id(sub: RepoHandle) -> str:
        parent_path = cast("SubmoduleRole", sub.submodule).parent_path
        return parents[parent_path].repo_id if parent_path else handle.repo_id

    for sub in handle.submodules:
        role = cast("SubmoduleRole", sub.submodule)
        if role.pinned:
            commits[role.path] = role.pinned
            entries[role.path] = RepoPublish(
                repo_id=sub.repo_id,
                merge_request=None,
                published=False,
                current_ref="" if sub.head_detached else sub.current_ref,
                submodule_path=role.path,
                root_repo_id=handle.repo_id,
                parent_repo_id=parent_repo_id(sub),
            )

    # A pinned child's work merged, but its commit is on no branch, so publishing it would propose that work again.
    publishable = [
        sub
        for sub in handle.submodules
        if (role := cast("SubmoduleRole", sub.submodule)).publish_block is None and not role.pinned
    ]
    for sub in sorted(publishable, key=lambda s: -cast("SubmoduleRole", s.submodule).path.count("/")):
        role = cast("SubmoduleRole", sub.submodule)
        children = [child for child in sub.direct_submodules if cast("SubmoduleRole", child.submodule).path in commits]
        record = {sub.child_path(child): commits[cast("SubmoduleRole", child.submodule).path] for child in children}
        publish, outcome = await _apublish_repo(
            ctx,
            sub,
            workspace,
            scope=replace(scope_base, submodules=True, record=MappingProxyType(record)),
            settings=settings,
            session_links=session_links,
            skip_ci=skip_ci,
            recovering=recovering,
            submodule_path=role.path,
            root_repo_id=handle.repo_id,
            parent_repo_id=parent_repo_id(sub),
        )
        if outcome is not None:
            for child in children:
                if (sha := outcome.recorded.get(sub.child_path(child))) is not None:
                    path = cast("SubmoduleRole", child.submodule).path
                    entries[path] = replace(entries[path], recorded_sha=sha)
            if outcome.remote_head and (outcome.published or role.path not in commits):
                commits[role.path] = outcome.remote_head
        # A pinned child that published nothing this turn keeps its pin's entry.
        if publish.published or publish.error or role.path not in entries:
            entries[role.path] = publish
    ordered = sorted(entries.values(), key=lambda entry: -entry.submodule_path.count("/"))
    record = {
        handle.child_path(child): commits[cast("SubmoduleRole", child.submodule).path]
        for child in handle.direct_submodules
        if cast("SubmoduleRole", child.submodule).path in commits
    }
    return ordered, record


def mark_recorded(publishes: Sequence[RepoPublish], recorded: Mapping[str, str]) -> list[RepoPublish]:
    """``publishes`` with ``recorded_sha`` set on the root's direct children its publish recorded (``recorded``, its
    ``PublishOutcome.recorded``, keyed by their ``submodule_path``)."""
    return [
        replace(publish, recorded_sha=sha) if (sha := recorded.get(publish.submodule_path)) is not None else publish
        for publish in publishes
    ]


def _pinned_children(handle: RepoHandle, record: Mapping[str, str]) -> frozenset[str]:
    """The ``record`` paths of ``handle``'s children that hold the merged commit their pin names (R21)."""
    pinned = set()
    for child in handle.direct_submodules:
        path = handle.child_path(child)
        if (pin := cast("SubmoduleRole", child.submodule).pinned) and record.get(path) == pin:
            pinned.add(path)
    return frozenset(pinned)


async def _apublish_repo(
    ctx: RuntimeCtx,
    handle: RepoHandle,
    workspace: Workspace,
    *,
    scope: PublishScope,
    settings: AgentSettings,
    session_links: SessionLinks | None,
    skip_ci: bool,
    recovering: bool,
    submodule_path: str = "",
    root_repo_id: str = "",
    parent_repo_id: str = "",
) -> tuple[RepoPublish, PublishOutcome | None]:
    """How ``handle``'s publish fared, and its outcome when it went through."""
    slug = handle.repository.slug
    branch = "" if handle.head_detached else handle.current_ref
    target: MergeRequest | None = None
    error_kind: str
    conflicted_paths: tuple[str, ...] = ()
    try:
        target = await aopen_branch_merge_request(handle, strict=True)
        publisher = GitChangePublisher(
            _extra_repo_ctx(ctx, handle), workspace.for_repo(handle), settings=settings, session_links=session_links
        )
        outcome = await publisher.publish(
            merge_request=target, skip_ci=skip_ci, as_draft=recovering and (target is None or target.draft), scope=scope
        )
    except UnresolvedMergeConflictsError as exc:
        logger.warning("Not publishing %s: %s", slug, exc)
        error = str(exc)
        error_kind = "conflicts"
        conflicted_paths = exc.paths
    except Exception as exc:
        logger.exception("Publishing to %s failed", slug)
        error = publish_failure(slug, exc)
        error_kind = publish_error_kind(exc)
    else:
        publish = RepoPublish(
            repo_id=handle.repo_id,
            merge_request=outcome.merge_request,
            published=outcome.published,
            current_ref=branch,
            pushed_sha=outcome.pushed_sha,
            diff_stats=outcome.diff_stats,
            created_merge_request=outcome.created_merge_request,
            kept_out=outcome.kept_out,
            submodule_path=submodule_path,
            root_repo_id=root_repo_id,
            parent_repo_id=parent_repo_id,
        )
        return publish, outcome
    failed = RepoPublish(
        repo_id=handle.repo_id,
        merge_request=target,
        published=False,
        current_ref=branch,
        error=error,
        error_kind=error_kind,
        conflicted_paths=conflicted_paths,
        submodule_path=submodule_path,
        root_repo_id=root_repo_id,
        parent_repo_id=parent_repo_id,
    )
    return failed, None


def publish_failure(slug: str, exc: Exception) -> str:
    return f"Publishing to {slug} failed ({type(exc).__name__})"


def _extra_repo_ctx(ctx: RuntimeCtx, handle: RepoHandle) -> RuntimeCtx:
    """``ctx`` seen through ``handle`` alone, minus the main repository's issue and the platform-issue references (in
    ``handle``'s merge request their ``Closes`` line would name an issue of ``handle``'s repository, not the one meant)
    and with every other reference only related: a ``Fixes`` line in each repository would close the work item when
    the first of them merges."""
    references = tuple(
        ref.model_copy(update={"relation": "relates"})
        for ref in ctx.references
        if ref.provider not in PLATFORM_ISSUE_PROVIDERS
    )
    scope = Scope.GLOBAL if ctx.scope == Scope.ISSUE else ctx.scope
    return replace(ctx, repos=(handle,), references=references, issue=None, scope=scope)


async def aopen_branch_merge_request(handle: RepoHandle, *, strict: bool = False) -> MergeRequest | None:
    """The open merge request from the branch ``handle``'s clone is on; ``None`` on a detached HEAD (a commit-pinned
    run, such as a SWE-bench eval on a raw SHA) or the default branch, which no run's merge request starts from.
    ``strict`` is :func:`~codebase.clients.base.aget_open_merge_request`'s."""
    slug = handle.repository.slug
    if handle.head_detached:
        logger.debug("Skipping MR lookup for %s: detached HEAD (commit-pinned run)", slug)
        return None
    if not handle.current_ref or handle.current_ref == handle.config.default_branch:
        return None
    return await aget_open_merge_request(handle.client, slug, handle.current_ref, strict=strict)
