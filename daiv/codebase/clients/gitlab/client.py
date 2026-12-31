from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, cast

from git import Git, GitCommandError, Repo
from gitlab import Gitlab, GitlabCreateError, GitlabOperationError
from gitlab.const import AccessLevel
from gitlab.exceptions import GitlabDeleteError, GitlabError, GitlabGetError
from gitlab.utils import EncodedId

from codebase.base import (
    Authorship,
    GitPlatform,
    HistoryAccount,
    HistoryCommit,
    HistoryItem,
    HistoryPage,
    HistoryState,
    Issue,
    Job,
    MergeRequest,
    MergeRequestCommit,
    MergeRequestDiffStats,
    Note,
    Pipeline,
    RepoAccessLevel,
    RepoMember,
    Repository,
    ReviewCheck,
    ReviewCheckState,
    TriggeredPipeline,
    User,
)
from codebase.clients import RepoClient
from codebase.clients.base import Emoji, GitAuthEnv, T, is_refused
from codebase.clients.gitlab.clone_tokens import get_ephemeral_clone_token, invalidate_clone_token
from codebase.clients.gitlab.utils import CHILD_PIPELINE_SOURCE, title_in_draft_state
from codebase.conf import settings as codebase_settings
from codebase.exceptions import (
    CloneCredentialUnavailableError,
    CloneRefNotFoundError,
    MergeRequestBranchNotVisibleError,
    PipelineRefusedError,
    RepositoryCodeHiddenError,
    ReviewCheckRefused,
)
from codebase.utils import is_git_auth_error_text, is_git_ref_not_found_text
from core.constants import BOT_NAME, REVIEW_CHECK_NAME, has_bot_label
from daiv import USER_AGENT

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Iterator

    import requests
    from gitlab.base import RESTObject
    from gitlab.v4.objects import (
        Project,
        ProjectCommitStatusManager,
        ProjectHook,
        ProjectIssue,
        ProjectIssueNote,
        ProjectMergeRequest,
        ProjectMergeRequestNote,
    )

    from codebase.base import Deadline
    from codebase.clients.base import CommentThread, WebhookSetupResult

    AwardEmojiTarget = ProjectIssue | ProjectIssueNote | ProjectMergeRequest | ProjectMergeRequestNote

logger = logging.getLogger("daiv.clients")

MERGE_REQUEST_COMMITS_CAP = 100
HISTORY_PAGE_SIZE = 100

# A just-pushed branch may not be visible to `POST /merge_requests` immediately (async post-receive lag,
# observed ~37s on GitLab 19.x); the budget must cover that tail, and exhaustion while the branch is
# confirmed pushed degrades to "branch pushed, MR pending" (see _create_merge_request_awaiting_branch).
MERGE_REQUEST_BRANCH_VISIBILITY_RETRY_BACKOFF_SECONDS = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)

# A freshly minted project access token (see :func:`get_ephemeral_clone_token`) is not always
# immediately accepted for git-over-HTTPS: GitLab appears to propagate the token's project
# authorization asynchronously after the create call returns (observed on git.eurotux.com /
# GitLab 19.x), so a clone issued microseconds later can be rejected with `could not read Username`
# (prompts are disabled). This is the same class of async-propagation race the MR-create retry above
# handles. Retry the *same* token on this backoff schedule (~15s over four retries, before one final
# attempt) until the authorization lands — re-minting instead would just produce another brand-new
# token that hits the same window.
CLONE_TOKEN_PROPAGATION_RETRY_BACKOFF_SECONDS = (1.0, 2.0, 4.0, 8.0)

# GitLab writes `refs/merge-requests/:iid/head` asynchronously after a push, and the MR pipeline API
# resolves its sha from that ref — so creating one straight after a push runs CI on the previous
# commit. Sized (~61s) off the branch-visibility tail above, the same class of race, but with the
# tail capped: doubling past a few seconds would spend longer *asleep* past a synced ref than the
# ref took to sync, and the publish holds a worker and a sandbox session while it waits.
MERGE_REQUEST_HEAD_REF_SYNC_RETRY_BACKOFF_SECONDS = (0.5, 1.0, 2.0, 4.0, *([6.0] * 9))

# A review check is cosmetic: the sync that sends it retries, so a transport retry only holds a worker.
_REVIEW_CHECK_REQUEST: dict[str, Any] = {"timeout": 10, "retry_transient_errors": False, "max_retries": 0}
# Never ``failed`` or ``canceled``: either would fail or cancel the merge request's pipeline.
_REVIEW_STATUS_STATES = {
    ReviewCheckState.QUEUED: "pending",
    ReviewCheckState.IN_PROGRESS: "running",
    ReviewCheckState.SUCCESS: "success",
}

# GitLab's own patterns for a ``ci_config_path`` outside the repository: an http(s) URL, or ``<file>.yml@<project>``.
_CI_CONFIG_OUTSIDE_REPOSITORY_RE = re.compile(r"https?://|\A.+ya?ml@.+\Z", re.DOTALL)

# GitLab's workflow-rules and empty-pipeline refusals, current and older wordings. English only: GitLab translates
# API errors into the user's preferred language, so the bot user must keep English.
_PIPELINE_REFUSED_MARKERS = (
    "The pipeline did not run",
    "The resulting pipeline would have been empty",
    "Pipeline filtered out by workflow rules",
    "Pipeline will not run for the selected trigger",
    "No stages / jobs for this pipeline",
)


def _is_clone_auth_error(error: GitCommandError) -> bool:
    """True when a clone failed because the remote rejected the credential (HTTP auth), as opposed
    to a missing branch, a bad URL, or a network error.

    Only auth rejections are worth retrying (with propagation backoff, then one re-mint); everything
    else would fail identically on a retry and so propagates immediately. A clone that under-matches
    would silently keep serving the dead cached token — the exact wedge this self-heal exists to
    break — so it reuses the shared marker set (:func:`codebase.utils.is_git_auth_error_text`) the push
    side uses. Keep the markers tight, though: with the retry loop, over-matching a non-credential
    failure (e.g. a proxy or WAF 403) now costs the full propagation-and-re-mint budget (~30s / up to
    ten attempts) before the real error surfaces.
    """
    return is_git_auth_error_text(f"{error.stderr or ''} {error}")


def _is_source_branch_missing_error(error: GitlabCreateError) -> bool:
    """True when GitLab rejected MR creation because the source branch isn't visible yet.

    Matches `400 {'source_branch': ['does not exist']}` — the signature of GitLab's post-push
    branch-visibility race. Stringifies the body so it matches whether python-gitlab surfaced
    ``error_message`` as the parsed dict or as a str.
    """
    if error.response_code != 400:
        return False
    body = str(error.error_message).lower()
    return "source_branch" in body and "does not exist" in body


@contextmanager
def _pipeline_refusal(subject: str) -> Generator[None]:
    """Raise :class:`PipelineRefusedError` for a pipeline create GitLab refused because the project's rules leave
    nothing to run for ``subject``; other create errors pass through.

    The 400 carries only GitLab's message, not its failure reason, so the message is the one signal there is.
    Stringifies the body like :func:`_is_source_branch_missing_error`.
    """
    try:
        yield
    except GitlabCreateError as exc:
        if exc.response_code == 400 and any(marker in str(exc.error_message) for marker in _PIPELINE_REFUSED_MARKERS):
            raise PipelineRefusedError(f"GitLab's CI rules run no pipeline for {subject}") from exc
        raise


def _is_award_emoji_taken_error(error: GitlabCreateError) -> bool:
    """True when GitLab rejected the award because this user already made it.

    Reported as `404 Award Emoji Name has already been taken`. Stringifies the body so it matches
    whether python-gitlab surfaced ``error_message`` as the parsed dict or as a str.
    """
    return error.response_code == 404 and "Award Emoji Name has already been taken" in str(error.error_message)


def _create_award_emoji(target: AwardEmojiTarget, emoji: Emoji, **request: Any):
    """Award `emoji` on an issue, MR or note, idempotently — an award already made is a success."""
    try:
        target.awardemojis.create({"name": emoji}, **request)
    except GitlabCreateError as e:
        if not _is_award_emoji_taken_error(e):
            raise


def _own_awards(target: AwardEmojiTarget, emoji: Emoji, user_id: int, **request: Any) -> Iterator[RESTObject]:
    """The awards of `emoji` user `user_id` made on `target`: at most one, as GitLab takes one per user and name."""
    for award in target.awardemojis.list(iterator=True, **request):
        if award.name == emoji and award.user["id"] == user_id:
            yield award


def _delete_award_emoji(target: AwardEmojiTarget, emoji: Emoji, user_id: int, **request: Any):
    """Take back the `emoji` user `user_id` awarded on `target`, idempotently — an award already gone is a success."""
    for award in _own_awards(target, emoji, user_id, per_page=100, **request):
        try:
            award.delete(**request)
        except GitlabDeleteError as e:
            if e.response_code != 404:
                raise
        return


@dataclass(frozen=True)
class _ListedPage:
    """A page of GitLab's merge request list, where the walk goes on (``None`` on the last one), and when it was
    asked for."""

    rows: list[dict[str, Any]]
    next: dict[str, Any] | None
    asked_at: datetime


class NoWaitGitlab(Gitlab):
    """A ``Gitlab`` whose calls never retry and never wait for a rate limit."""

    def http_request(self, *args: Any, **kwargs: Any) -> requests.Response:
        kwargs |= {"obey_rate_limit": False, "retry_transient_errors": False, "max_retries": 0}
        return super().http_request(*args, **kwargs)


class GitLabClient(RepoClient):
    """
    GitLab client to interact with GitLab repositories.
    """

    client: Gitlab  # ty: ignore[incompatible-mutable-override]
    git_platform = GitPlatform.GITLAB
    reacts_while_reviewing = True
    _skips_unsupported: ClassVar[bool] = False

    def __init__(self, auth_token: str, url: str | None = None, *, no_wait: bool = False):
        self.client = (NoWaitGitlab if no_wait else Gitlab)(
            url=url,
            private_token=auth_token,
            timeout=10,
            keep_base_url=True,
            retry_transient_errors=True,
            user_agent=USER_AGENT,
        )

    def _get_commit_email(self) -> str:
        """
        Resolve the best available email for commit attribution.
        """
        self.client.auth()
        if user := self.client.user:
            for email_attr in ("commit_email", "public_email", "email"):
                if (email := getattr(user, email_attr, None)) and isinstance(email, str) and email.strip():
                    return email
            return f"{user.username}@users.noreply.gitlab.com"

        return f"{self.current_user.username}@users.noreply.gitlab.com"

    def _configure_commit_identity(self, repo: Repo) -> None:
        """
        Configure repository-local git identity to match the GitLab bot user.
        """
        bot_username = self.current_user.username
        bot_email = self._get_commit_email()

        with repo.config_writer() as writer:
            writer.set_value("user", "name", bot_username)
            writer.set_value("user", "email", bot_email)

    # Repository
    def get_repository(self, repo_id: str) -> Repository:
        """
        Get a repository.

        Args:
            repo_id: The repository ID.

        Returns:
            The repository object.

        Raises:
            RepositoryCodeHiddenError: the bot user can't read the project's code.
        """
        project = self.client.projects.get(repo_id)
        try:
            default_branch = project.default_branch
        except AttributeError as err:
            raise RepositoryCodeHiddenError(repo_id) from err
        return Repository(
            pk=cast("int", project.get_id()),
            slug=project.path_with_namespace,
            name=project.name,
            clone_url=f"{self.client.url}/{project.path_with_namespace}.git",
            html_url=project.web_url,
            default_branch=default_branch,
            git_platform=self.git_platform,
            topics=project.topics,
            activity_at=project.last_activity_at,
        )

    def list_repositories(
        self, search: str | None = None, topics: list[str] | None = None, limit: int | None = None
    ) -> list[Repository]:
        """
        List all repositories.

        Args:
            search: The search query.
            topics: The topics to filter the repositories.
            limit: Maximum number of repositories to return. None means no limit.

        Returns:
            The list of repositories.
        """
        optional_kwargs: dict[str, Any] = {}
        if search:
            optional_kwargs["search"] = search
            optional_kwargs["search_namespaces"] = True
        if topics:
            optional_kwargs["topic"] = ",".join(topics)
        if limit is not None:
            optional_kwargs["per_page"] = min(limit, 100)

        # The listing is ordered by a mutable key (last_activity_at), so a paginated iterator can
        # surface the same project on two pages when its activity shifts mid-iteration. Dedupe by
        # slug as we go — in-loop rather than a post-hoc pass so `limit` bounds unique repos and the
        # early break is preserved. Callers rely on one entry per slug (see abstract list_repositories).
        repos: list[Repository] = []
        seen: set[str] = set()
        for project in self.client.projects.list(
            iterator=True,
            archived=False,
            simple=True,
            membership=True,
            min_access_level=40,  # 40 is the access level for the maintainer role
            order_by="last_activity_at",
            sort="desc",
            **optional_kwargs,
        ):
            slug = project.path_with_namespace
            if slug in seen:
                continue
            seen.add(slug)
            repos.append(
                Repository(
                    pk=cast("int", project.get_id()),
                    slug=slug,
                    name=project.name,
                    clone_url=f"{self.client.url}/{slug}.git",
                    html_url=project.web_url,
                    default_branch=project.default_branch,
                    git_platform=self.git_platform,
                    topics=project.topics,
                    activity_at=project.last_activity_at,
                )
            )
            if limit is not None and len(repos) >= limit:
                break
        return repos

    def get_repository_languages(self, repo_id: str) -> dict[str, float]:
        """GitLab already reports each language as a percentage of the repository's code.

        A project whose repository is disabled or hidden from the bot (403/404) has no languages to report.
        """
        try:
            languages = self.client.projects.get(repo_id, lazy=True).languages()
        except GitlabGetError as exc:
            if exc.response_code in (403, 404):
                return {}
            raise
        return {name: round(float(share), 1) for name, share in languages.items()}  # ty: ignore[missing-union-attribute]

    def list_repository_members(self, repo_id: str) -> list[RepoMember]:
        """
        List all project members (direct, inherited and shared-group) with their effective
        access level normalized to :class:`RepoAccessLevel`.

        Non-active accounts (blocked/awaiting) and levels below Reporter are omitted. The
        ``members/all`` endpoint already reports the effective (share-clamped) level. A user
        can surface more than once (direct + inherited + shared-group grants); members are
        deduplicated by uid, keeping the highest level, so the result never violates the
        ``(provider, uid, repo_id)`` uniqueness the sync task relies on.

        Args:
            repo_id: The repository ID.

        Returns:
            The list of members holding at least READ access, one entry per user.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        members: list[RepoMember] = []
        for member in project.members_all.list(iterator=True):
            if getattr(member, "state", "active") != "active":
                continue
            if member.access_level >= AccessLevel.DEVELOPER:
                level = RepoAccessLevel.WRITE
            elif member.access_level >= AccessLevel.REPORTER:
                level = RepoAccessLevel.READ
            else:
                continue
            members.append(RepoMember(uid=str(member.id), username=member.username, access_level=level))
        return self._dedupe_members(members)

    def is_branch_protected(self, repo_id: str, branch: str) -> bool:
        """
        Resolve protection via ``GET /projects/:id/repository/branches/:branch``; the
        ``protected`` flag covers both exact-name and wildcard rules. Fails closed on any
        error from the GitLab call — SDK exceptions and transport-layer failures (TLS,
        DNS, connection reset) alike, and a missing branch: a push DAIV can't confirm is
        allowed doesn't happen.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        try:
            return bool(project.branches.get(branch).protected)
        except Exception:  # noqa: BLE001 — fail closed on SDK + transport errors per docstring
            logger.warning("Failed to check protection for %s@%s; assuming protected", repo_id, branch, exc_info=True)
            return True

    def list_branches(self, repo_id: str, search: str | None = None, limit: int = 20) -> list[str]:
        """
        Return up to ``limit`` branch names, optionally filtered by server-side substring ``search``.
        Branches are ordered by commit recency (most recent first).
        """
        project = self.client.projects.get(repo_id, lazy=True)
        kwargs: dict[str, Any] = {"per_page": min(limit, 100), "sort": "updated_desc"}
        if search:
            kwargs["search"] = search
        names: list[str] = []
        for branch in project.branches.list(iterator=True, **kwargs):
            names.append(branch.name)
            if len(names) >= limit:
                break
        return names

    def get_repository_file(self, repo_id: str, file_path: str, ref: str) -> str | None:
        """
        Get the content of a file in a repository.

        Args:
            repo_id: The repository ID.
            file_path: The file path.
            ref: The branch or tag name.

        Returns:
            The content of the file, or None when it doesn't exist.

        Raises:
            UnicodeDecodeError: The file isn't UTF-8 text.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        try:
            project_file = project.files.get(file_path=file_path, ref=ref)
        except GitlabOperationError as e:
            if e.response_code == 404:
                return None
            raise e
        return project_file.decode().decode()

    def set_repository_webhooks(
        self,
        repo_id: str,
        url: str,
        push_events_branch_filter: str | None = None,
        enable_ssl_verification: bool = True,
        secret_token: str | None = None,
        update: bool = False,
    ) -> WebhookSetupResult:
        """
        Set webhooks for a repository.

        Args:
            repo_id: The repository ID.
            url: The webhook URL.
            push_events_branch_filter: Filter to apply on branches for push events.
            enable_ssl_verification: Whether to enable SSL verification.
            secret_token: Secret token for webhook validation.
            update: Whether to update existing webhooks. If False, existing webhooks are skipped.

        Returns:
            The result of the webhook setup operation.
        """
        from codebase.clients.base import WebhookSetupResult

        project = self.client.projects.get(repo_id, lazy=True)
        data = {
            "url": url,
            "name": BOT_NAME,
            "description": f"WebHooks for {BOT_NAME} integration.",
            "push_events": True,
            "issues_events": True,
            "note_events": True,
            "merge_requests_events": True,
            "pipeline_events": True,
            "enable_ssl_verification": enable_ssl_verification,
            "push_events_branch_filter": push_events_branch_filter or "",
            "branch_filter_strategy": "wildcard" if push_events_branch_filter else "all_branches",
            "token": secret_token,
        }
        if project_hook := self._get_repository_hook_by_name(repo_id, data["name"]):
            if not update:
                return WebhookSetupResult.SKIPPED
            for key, value in data.items():
                setattr(project_hook, key, value)
            project_hook.save()
            return WebhookSetupResult.UPDATED

        project.hooks.create(data)
        return WebhookSetupResult.CREATED

    def _get_repository_hook_by_name(self, repo_id: str, name: str) -> ProjectHook | None:
        """
        Get a webhook by name.

        Args:
            repo_id: The repository ID.
            name: The webhook name.

        Returns:
            The webhook object if it exists, otherwise None.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        for hook in project.hooks.list(get_all=True, iterator=True):
            if hook.name == name:
                return cast("ProjectHook", hook)  # ty: ignore[redundant-cast]
        return None

    @contextmanager
    def load_repo(self, repository: Repository, sha: str) -> Generator[Repo]:
        """
        Clone a repository to a temporary directory.

        Args:
            repository: The repository.
            sha: The commit sha.

        Yields:
            The repository object cloned to the temporary directory.
        """
        from codebase.clients.utils import safe_slug

        with tempfile.TemporaryDirectory(prefix=f"{safe_slug(repository.slug)}-{repository.pk}") as tmpdir:
            logger.debug("Cloning repository %s to %s", repository.clone_url, tmpdir)

            clone_dir = Path(tmpdir) / "repo"
            try:
                repo = self._clone(repository, sha, clone_dir)
            except GitCommandError as e:
                if is_git_ref_not_found_text(f"{e.stderr or ''} {e}"):
                    raise CloneRefNotFoundError(sha, repository.slug) from e
                raise
            self._configure_commit_identity(repo)
            yield repo

    def _clone(self, repository: Repository, sha: str, clone_dir: Path) -> Repo:
        """
        Clone ``repository`` at ``sha`` into ``clone_dir`` through :meth:`with_git_auth`.

        The credential rides a command-scoped env header (:class:`GitAuthEnv`) instead of the
        clone URL, so it never persists in ``.git/config`` — which is seeded into the sandbox —
        or appears on argv. In-sandbox git authenticates via the egress proxy's injected header;
        local-mode (sandbox-disabled) git gets the same env per invocation via
        :meth:`RepoClient.get_git_auth_env`. LFS content is never smudged here, whatever the worker's git config says:
        ``RepoCheckout`` fetches it when the repository asks for it.
        """

        def clone_with(auth_env: GitAuthEnv | None) -> Repo:
            # git refuses to clone into a non-empty directory, so a rejected attempt's partial clone goes first.
            shutil.rmtree(clone_dir, ignore_errors=True)
            clone_dir.mkdir(exist_ok=True)
            return Repo.clone_from(
                repository.clone_url,
                clone_dir,
                branch=sha,
                env={**(auth_env.as_env() if auth_env else {}), "GIT_LFS_SKIP_SMUDGE": "1"},
            )

        return self.with_git_auth(repository, clone_with)

    def probe_branch(self, repository: Repository, branch: str) -> bool:
        """
        Ask the remote for ``branch`` with ``git ls-remote``, authenticated through :meth:`with_git_auth` like
        :meth:`_clone`, so the cached clone token the sandbox's egress then carries is one git accepts. A token git
        still rejects raises, as the clone would after the same wait. Any other failure reads as ``False``: the caller
        clones, which reports the real error.
        """

        def heads(auth_env: GitAuthEnv | None) -> str:
            git = Git()
            if auth_env is not None:
                git.update_environment(**auth_env.as_env())
            return git.ls_remote("--heads", repository.clone_url, f"refs/heads/{branch}")  # ty: ignore[invalid-explicit-return]

        try:
            listing = self.with_git_auth(repository, heads)
        except GitCommandError as e:
            if _is_clone_auth_error(e):
                raise
            logger.warning("Could not probe %s for branch %r; cloning instead", repository.slug, branch, exc_info=True)
            return False
        return any(line.split("\t", 1)[-1] == f"refs/heads/{branch}" for line in listing.splitlines())

    def with_git_auth(
        self, repository: Repository, operation: Callable[[GitAuthEnv | None], T], *, scoped_only: bool = False
    ) -> T:
        """
        Run ``operation`` with ``repository``'s clone credential, tolerating clone-token propagation lag and healing a
        genuinely stale cached token. ``operation`` signals an auth rejection by raising ``GitCommandError``.

        Two distinct auth-failure modes are handled, in order:

        1. **Propagation lag.** A just-minted project access token can be briefly rejected while
           GitLab propagates its authorization (see
           :const:`CLONE_TOKEN_PROPAGATION_RETRY_BACKOFF_SECONDS`). Retry the *same* token on the
           backoff schedule — re-minting here would only produce another token in the same window.
        2. **Genuinely dead cached token.** A clone token is cached for a day but the token behind
           it can die sooner (revoked, project/instance reset). Because the cache is consulted
           before any API call, a dead token would otherwise be served to — and fail — every clone
           of the project until the cache window closes. So once the propagation retries are
           exhausted and the token still fails auth, drop it and re-mint once (the fresh token then
           gets the same propagation tolerance).

        The PAT fallback gets neither: it is long-lived, so an auth rejection is a real
        misconfiguration rather than a propagation blip, and there is no ephemeral token to evict.
        ``scoped_only`` never falls back to the PAT, which reaches every project the bot user can:
        a failed mint raises ``CloneCredentialUnavailableError``.
        """

        def attempt(token: str) -> T:
            auth_env = GitAuthEnv.for_token(repository.clone_url, token)
            if token == self.client.private_token:
                return operation(auth_env)
            return self._await_token_propagation(operation, auth_env, repository)

        token = self._get_clone_token(repository, scoped_only=scoped_only)
        try:
            return attempt(token)
        except GitCommandError as e:
            if token == self.client.private_token or not _is_clone_auth_error(e):
                raise
            logger.warning(
                "Git access to %s kept being rejected for authentication after the propagation window; "
                "dropping the cached ephemeral token and retrying with a freshly minted one.",
                repository.slug,
            )
            invalidate_clone_token(repository.pk)
            return attempt(self._get_clone_token(repository, scoped_only=scoped_only))

    def _await_token_propagation(
        self, operation: Callable[[GitAuthEnv | None], T], auth_env: GitAuthEnv, repository: Repository
    ) -> T:
        """Run ``operation`` with ``auth_env``, retrying past GitLab's clone-credential propagation lag.

        A freshly minted project access token is not always immediately accepted for
        git-over-HTTPS (see :const:`CLONE_TOKEN_PROPAGATION_RETRY_BACKOFF_SECONDS`); retry the same
        token on the backoff schedule until the authorization lands. A non-auth failure (missing
        branch, bad URL, network) propagates immediately — waiting won't fix it.
        """
        retries = CLONE_TOKEN_PROPAGATION_RETRY_BACKOFF_SECONDS
        for attempt, delay in enumerate(retries, start=1):
            try:
                return operation(auth_env)
            except GitCommandError as e:
                if not _is_clone_auth_error(e):
                    raise
                logger.warning(
                    "Git access to %s was rejected for authentication (retry %d/%d in %.1fs); a freshly "
                    "minted clone token may not have propagated yet.",
                    repository.slug,
                    attempt,
                    len(retries),
                    delay,
                )
                time.sleep(delay)
        # Retries exhausted: this final attempt's result — or its error, if the token never became
        # valid — is the caller's to handle.
        return operation(auth_env)

    def _get_clone_token(self, repository: Repository, *, scoped_only: bool = False) -> str:
        """
        Resolve the credential that authenticates the clone (via env header, never the URL).

        Prefers a short-lived project-scoped access token so the credential — which also feeds
        the sandbox egress proxy's injected header — cannot reach beyond this project's
        repository. Falls back to the configured PAT when the token cannot be provisioned
        (e.g. PAT user below Maintainer, GitLab.com Free tier), unless
        ``CODEBASE_GITLAB_PAT_FALLBACK`` is off or ``scoped_only`` is set, in which case the clone fails instead. Commit
        identity is unaffected: _configure_commit_identity resolves the bot user through the PAT-authenticated client
        either way.

        Logged per clone: the mint-time warning in clone_tokens fires once per negative-cache
        window on a single worker, while every clone in that window authenticates with the
        full-API PAT — each one should say so in its own log stream.
        """
        if token := get_ephemeral_clone_token(self.client, repository.pk):
            logger.debug("Cloning %s with an ephemeral project access token", repository.slug)
            return token
        if not scoped_only and (pat := self._fallback_pat()):
            logger.info("Cloning %s with the configured PAT (ephemeral clone token unavailable)", repository.slug)
            return pat
        raise CloneCredentialUnavailableError(
            f"Cannot authenticate git access to {repository.slug}: no project access token could be created, and "
            "the personal access token can't stand in (CODEBASE_GITLAB_PAT_FALLBACK is off, "
            "CODEBASE_GITLAB_AUTH_TOKEN is unset, or the access needs a token for this repository alone). DAIV's logs "
            "have the cause."
        )

    def _fallback_pat(self) -> str | None:
        """The PAT standing in for a missing ephemeral clone token, or ``None`` when it is unset or
        ``CODEBASE_GITLAB_PAT_FALLBACK`` forbids it."""
        if not codebase_settings.GITLAB_PAT_FALLBACK:
            return None
        return self.client.private_token or None

    def _git_egress_token(self, repository: Repository, *, scoped_only: bool = False) -> str | None:
        """Same credential as the clone (see :meth:`_get_clone_token`); ``None`` (host-only
        reachability) when there is none. ``scoped_only`` raises instead of falling back to the PAT."""
        if scoped_only:
            return self._get_clone_token(repository, scoped_only=True)
        return get_ephemeral_clone_token(self.client, repository.pk) or self._fallback_pat()

    def push_uses_ephemeral_token(self, repository: Repository) -> bool:
        # Asserts the credential *kind*, not the token value: a day-cache expiry mid-turn re-mints
        # another ephemeral token, so this boolean stays stable even when the value differs.
        return get_ephemeral_clone_token(self.client, repository.pk) is not None

    def ci_config_file(self, repo_id: str) -> str | None:
        """The repository path ``ci_config_path`` names (blank means ``.gitlab-ci.yml``), or ``None`` when the
        project's CI may come from outside the repository: a config in another project or at a URL, a compliance
        framework, or a ``ci_config_path`` this token is not shown. Auto DevOps does not count: GitLab falls back to
        its built-in template, which includes nothing the ephemeral token's bot cannot read. Pipeline execution
        policies are not visible here, so a project whose CI comes only from one reads as having none."""
        project = self.client.projects.get(repo_id)
        if "ci_config_path" not in project.attributes or project.attributes.get("compliance_frameworks"):
            return None
        config_path = project.attributes["ci_config_path"] or ".gitlab-ci.yml"
        if _CI_CONFIG_OUTSIDE_REPOSITORY_RE.search(config_path):
            return None
        return config_path

    # Issue
    def get_issue(self, repo_id: str, issue_id: int) -> Issue:
        """
        Get an issue.
        API documentation: https://docs.gitlab.com/ee/api/issues.html#single-issue

        Args:
            repo_id: The repository ID.
            issue_id: The issue ID.

        Returns:
            The issue object.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        issue = project.issues.get(issue_id)
        return Issue(
            id=issue.id,
            iid=issue.iid,
            title=issue.title,
            description=issue.description,
            state=issue.state,
            labels=issue.labels,
            assignee=User(
                id=issue.assignee.get("id"), username=issue.assignee.get("username"), name=issue.assignee.get("name")
            )
            if issue.assignee
            else None,
            author=User(
                id=issue.author.get("id"), username=issue.author.get("username"), name=issue.author.get("name")
            ),
        )

    def create_issue(self, repo_id: str, title: str, description: str, labels: list[str] | None = None) -> int:
        """
        Create an issue in a repository.
        API documentation: https://docs.gitlab.com/ee/api/issues.html#new-issue

        Args:
            repo_id: The repository ID.
            title: The issue title.
            description: The issue description.
            labels: Optional list of labels to apply to the issue.

        Returns:
            The created issue IID.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        issue_data = {"title": title, "description": description}
        if labels:
            issue_data["labels"] = ",".join(labels)
        issue = project.issues.create(issue_data)
        return issue.iid

    def get_issue_note(self, repo_id: str, issue_id: int, note_id: int) -> Note:
        """
        Get a note on an issue.

        Args:
            repo_id: The repository ID.
            issue_id: The issue IID.
            note_id: The note ID.

        Returns:
            The note.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        issue = project.issues.get(issue_id, lazy=True)
        return Note.model_validate(issue.notes.get(note_id).attributes)

    def get_issue_labeler(self, repo_id: str, issue_id: int, labels: Collection[str]) -> User | None:
        """
        The account that last added one of ``labels`` to the issue, from its label events.
        API documentation: https://docs.gitlab.com/ee/api/resource_label_events.html

        Args:
            repo_id: The repository ID.
            issue_id: The issue IID.
            labels: The label names, matched ignoring case.

        Returns:
            The account, or ``None`` when no one added any of them.
        """
        issue = self.client.projects.get(repo_id, lazy=True).issues.get(issue_id, lazy=True)
        last = max(
            (
                event
                for event in issue.resourcelabelevents.list(iterator=True, per_page=100)
                if event.action == "add"
                and event.label
                and has_bot_label([event.label.get("name", "")], labels)
                and event.user
            ),
            key=lambda event: event.id,
            default=None,
        )
        return None if last is None else User.model_validate(last.user)

    def create_issue_comment(
        self, repo_id: str, issue_id: int, body: str, reply_to_id: str | None = None
    ) -> str | None:
        """
        Comment on an issue.

        Args:
            repo_id: The repository ID.
            issue_id: The issue ID.
            body: The comment body.

        Returns:
            The comment ID.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        issue = project.issues.get(issue_id, lazy=True)
        if reply_to_id:
            discussion = issue.discussions.get(reply_to_id, lazy=True)
            return discussion.notes.create({"body": body}).id
        return issue.notes.create({"body": body}).id

    def create_issue_emoji(self, repo_id: str, issue_id: int, emoji: Emoji, note_id: int | None = None):
        """
        Create an emoji direclty on an issue or on an issue note.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        issue = project.issues.get(issue_id, lazy=True)
        target = issue.notes.get(note_id, lazy=True) if note_id is not None else issue
        _create_award_emoji(target, emoji)

    def has_issue_reaction(self, repo_id: str, issue_id: int, emoji: Emoji) -> bool:
        """
        Check if an issue has a specific emoji reaction from the current user.

        Args:
            repo_id: The repository ID.
            issue_id: The issue ID.
            emoji: The emoji to check for.

        Returns:
            True if the issue has the reaction, False otherwise.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        issue = project.issues.get(issue_id, lazy=True)
        return any(_own_awards(issue, emoji, self.current_user.id))

    # Merge request
    def update_or_create_merge_request(
        self,
        repo_id: str,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
        labels: list[str] | None = None,
        assignee_id: str | int | None = None,
        as_draft: bool = False,
    ) -> MergeRequest:
        """
        Create a merge request in a repository or update an existing one if it already exists.

        Args:
            repo_id: The repository ID.
            source_branch: The source branch.
            target_branch: The target branch.
            title: The title of the merge request.
            description: The description of the merge request.
            labels: The list of labels.
            assignee_id: The assignee ID.
            as_draft: Whether to create the merge request as a draft.

        Returns:
            The merge request data.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        title = title_in_draft_state(title, draft=as_draft)
        payload = {
            "source_branch": source_branch,
            "target_branch": target_branch,
            "title": title,
            "description": description,
            "labels": labels or [],
            "assignee_id": assignee_id,
        }
        try:
            merge_request = self._create_merge_request_awaiting_branch(project, payload, source_branch)
            return self._serialize_merge_request(repo_id, merge_request)
        except GitlabCreateError as e:
            if e.response_code != 409:
                raise e
            if merge_requests := project.mergerequests.list(
                source_branch=source_branch, target_branch=target_branch, state="opened", iterator=True
            ):
                merge_request = merge_requests.next()
                merge_request.title = title
                merge_request.description = description
                merge_request.labels = labels or []
                merge_request.assignee_id = assignee_id
                merge_request.save()
                return self._serialize_merge_request(repo_id, merge_request)
            raise e

    def _create_merge_request_awaiting_branch(
        self, project: Any, payload: dict[str, Any], source_branch: str
    ) -> ProjectMergeRequest:
        """Create the merge request, retrying past GitLab's post-push branch-visibility race.

        The agent commits and pushes ``source_branch`` (from inside the sandbox) and then asks the
        GitLab API to open the MR in the same instant. GitLab can briefly report the just-pushed
        branch as missing (see :func:`_is_source_branch_missing_error`); retry the create on the
        backoff schedule until the branch is visible. Any other ``GitlabCreateError`` (e.g. the 409
        for an MR that already exists) propagates immediately for the caller to handle.
        """
        retries = MERGE_REQUEST_BRANCH_VISIBILITY_RETRY_BACKOFF_SECONDS
        for attempt, delay in enumerate(retries, start=1):
            try:
                return project.mergerequests.create(payload)
            except GitlabCreateError as e:
                if not _is_source_branch_missing_error(e):
                    raise
                logger.warning(
                    "MR create reported source branch '%s' missing right after push (retry %d/%d in %.1fs); "
                    "GitLab's branch view is lagging the push.",
                    source_branch,
                    attempt,
                    len(retries),
                    delay,
                )
                time.sleep(delay)
        # Retries exhausted: if the branch still isn't visible but is confirmed pushed, degrade to a
        # recoverable error (see MergeRequestBranchNotVisibleError); anything else surfaces unchanged.
        try:
            return project.mergerequests.create(payload)
        except GitlabCreateError as e:
            if _is_source_branch_missing_error(e) and self._branch_exists(project, source_branch):
                logger.error(
                    "MR create for '%s' still reports the branch missing after the full retry budget, but the "
                    "branch exists on the remote — GitLab's branch view is lagging the push. Degrading to "
                    "'branch pushed, MR pending'.",
                    source_branch,
                )
                raise MergeRequestBranchNotVisibleError(source_branch) from e
            raise

    @staticmethod
    def _branch_exists(project: Any, source_branch: str) -> bool:
        """True when ``source_branch`` is confirmed present on the remote (the push landed in Gitaly).

        Distinguishes GitLab's post-push branch-visibility lag (branch exists; MR-create just can't see
        it yet) from a branch that never made it. Any lookup failure — SDK error or unwrapped transport
        error (TLS/DNS/reset) — is treated as "not confirmed", so the caller re-raises the original
        create error instead of this incidental one; the probe failure is logged for diagnosis.
        """
        try:
            project.branches.get(source_branch)
        except Exception:  # noqa: BLE001 — SDK + transport failures both mean "not confirmed"
            logger.warning("Could not confirm branch '%s' exists after MR-create retries", source_branch, exc_info=True)
            return False
        return True

    def get_merge_request_by_branches(self, repo_id: str, source_branch: str) -> MergeRequest | None:
        """
        Return the open merge request whose source branch is ``source_branch`` (any target), or ``None``.

        A source branch can feed several open MRs (to different targets); ``order_by``/``sort`` pin the
        pick to the oldest so the choice is deterministic rather than API-default ordering.

        Args:
            repo_id: The repository ID.
            source_branch: The source branch.

        Returns:
            The oldest open MR with this source branch, otherwise ``None``.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        listed = project.mergerequests.list(
            source_branch=source_branch, state="opened", order_by="created_at", sort="asc", iterator=True
        )
        merge_requests = (mr for mr in listed if not self._is_from_fork(mr))
        merge_request = next(merge_requests, None)
        if merge_request is None:
            return None
        if next(merge_requests, None) is not None:
            logger.warning(
                "Multiple open MRs for source branch %s in %s; using the oldest (!%s).",
                source_branch,
                repo_id,
                merge_request.iid,
            )
        return self._serialize_merge_request(repo_id, merge_request)

    def update_merge_request(
        self,
        repo_id: str,
        merge_request_id: int,
        as_draft: bool | None = None,
        title: str | None = None,
        description: str | None = None,
        labels: list[str] | None = None,
        assignee_id: str | int | None = None,
    ) -> MergeRequest:
        """
        Update an existing merge request if it has changes.

        Args:
            repo_id: The repository ID.
            merge_request_id: The merge request ID.
            as_draft: Whether to set the merge request as a draft.
            title: The title of the merge request.
            description: The description of the merge request.
            labels: The labels of the merge request.
            assignee_id: The assignee ID of the merge request.

        Returns:
            The merge request.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        merge_request = project.mergerequests.get(merge_request_id)

        if as_draft is not None:
            title = title_in_draft_state(merge_request.title if title is None else title, draft=as_draft)
            if title == merge_request.title and merge_request.work_in_progress != as_draft:
                logger.warning(
                    "Could not mark %s!%s as %s: GitLab reads the draft state from the title, and '%s' has no "
                    "draft prefix to add or remove.",
                    repo_id,
                    merge_request_id,
                    "a draft" if as_draft else "ready",
                    title,
                )

        has_changes = False
        if title is not None and merge_request.title != title:
            merge_request.title = title
            has_changes = True
        if description is not None and merge_request.description != description:
            merge_request.description = description
            has_changes = True
        if labels is not None and any(label.title not in labels for label in merge_request.labels):
            mr_label_titles = [label.title for label in merge_request.labels]
            merge_request.labels += [label for label in labels if label not in mr_label_titles]
            has_changes = True
        if assignee_id is not None and merge_request.assignee_id != assignee_id:
            merge_request.assignee_id = assignee_id
            has_changes = True

        if has_changes:
            merge_request.save()

        return self._serialize_merge_request(repo_id, merge_request)

    def create_merge_request_comment(
        self, repo_id: str, merge_request_id: int, body: str, reply_to: CommentThread | None = None
    ) -> str | None:
        """
        Comment on a merge request.

        Args:
            repo_id: The repository ID.
            merge_request_id: The merge request ID.
            body: The comment body.
            reply_to: The discussion to reply in.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        merge_request = project.mergerequests.get(merge_request_id, lazy=True)
        if reply_to:
            discussion = merge_request.discussions.get(reply_to.id, lazy=True)
            return discussion.notes.create({"body": body}).id
        return merge_request.notes.create({"body": body}).id

    def trigger_merge_request_pipeline(
        self, repo_id: str, merge_request_id: int, expected_sha: str | None = None
    ) -> TriggeredPipeline:
        """Create an MR pipeline (``POST .../merge_requests/:iid/pipelines``). Runs as the PAT user
        (DAIV's bot user), so cross-project CI includes resolve with its permissions.

        ``expected_sha`` is the sha the caller just pushed: wait for GitLab's MR head ref to carry it
        before creating, or the pipeline runs on the previous commit (see
        :const:`MERGE_REQUEST_HEAD_REF_SYNC_RETRY_BACKOFF_SECONDS`). Without one there is nothing to
        wait for and ``head_synced`` is False — the created pipeline's commit is simply unverified.

        The returned ``head_synced`` is what the caller should judge the pipeline by. The created
        pipeline's own ``sha`` is not comparable to ``expected_sha`` on a project with merged-results
        pipelines, where it is a synthetic merge commit rather than the branch head.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        head_synced = bool(expected_sha and self._await_merge_request_head_ref(project, merge_request_id, expected_sha))
        merge_request = project.mergerequests.get(merge_request_id, lazy=True)
        with _pipeline_refusal(f"MR !{merge_request_id}"):
            pipeline = merge_request.pipelines.create()
        return TriggeredPipeline(pipeline=self._to_pipeline(pipeline, with_jobs=False), head_synced=head_synced)

    def trigger_branch_pipeline(self, repo_id: str, branch: str, expected_sha: str | None = None) -> TriggeredPipeline:
        """Create a pipeline on ``branch``'s head (``POST /projects/:id/pipeline``, source ``api``) as the PAT user.

        A push moves the branch ref before it returns, so there is nothing to wait for: ``head_synced`` is whether
        the pipeline runs on ``expected_sha``, which a push landing in between would carry it past.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        with _pipeline_refusal(f"branch '{branch}'"):
            pipeline = project.pipelines.create({"ref": branch})
        return TriggeredPipeline(
            pipeline=self._to_pipeline(pipeline, with_jobs=False),
            head_synced=expected_sha is not None and pipeline.sha == expected_sha,
        )

    def _await_merge_request_head_ref(self, project: Project, merge_request_id: int, expected_sha: str) -> bool:
        """Block until ``refs/merge-requests/:iid/head`` resolves to ``expected_sha``, returning
        whether it did within the budget.

        The ref is what the MR pipeline API resolves its sha from, so it is polled directly rather
        than the MR's ``sha`` attribute, which GitLab refreshes from the same async work but not
        necessarily in the same instant.

        Any lookup failure counts as "not yet" — the ref legitimately 404s until GitLab writes it —
        so the broad ``except`` mirrors :meth:`_branch_exists`: python-gitlab re-raises transport
        errors (TLS/DNS/reset/timeout) unwrapped, and losing the pipeline over one would be a worse
        outcome than creating it unverified. The per-call ``retry_transient_errors=False`` keeps the
        backoff above the *whole* budget; the client's default would retry each 5xx ten times inside
        every poll, turning a minute of waiting into a wedged publish.
        """
        ref = f"refs/merge-requests/{merge_request_id}/head"
        last_error: str | None = None
        for attempt, delay in enumerate((*MERGE_REQUEST_HEAD_REF_SYNC_RETRY_BACKOFF_SECONDS, None), start=1):
            try:
                if project.commits.get(ref, retry_transient_errors=False).id == expected_sha:
                    if attempt > 1:
                        logger.info(
                            "MR !%s head ref reached %s after %d polls", merge_request_id, expected_sha, attempt
                        )
                    return True
                last_error = None
            except Exception as e:  # noqa: BLE001 - SDK + transport failures both mean "not yet"
                last_error = repr(e)  # the exception itself pins its traceback for the whole budget
            if delay is None:
                break
            time.sleep(delay)
        logger.error(
            "MR !%s head ref never reached the pushed commit %s within the retry budget; creating the "
            "pipeline anyway — it will run on whatever commit GitLab has for the MR. Last lookup error: %s",
            merge_request_id,
            expected_sha,
            last_error,
        )
        return False

    def _to_pipeline(self, pipeline, *, with_jobs: bool = True) -> Pipeline:
        jobs = pipeline.jobs.list(all=True, per_page=100) if with_jobs else []
        return Pipeline(
            id=pipeline.id,
            iid=getattr(pipeline, "iid", None),
            sha=pipeline.sha,
            status=pipeline.status,
            web_url=pipeline.web_url,
            jobs=[
                Job(
                    id=job.id,
                    name=job.name,
                    status=job.status,
                    stage=job.stage,
                    allow_failure=job.allow_failure,
                    failure_reason=getattr(job, "failure_reason", None),
                )
                for job in jobs
            ],
        )

    def get_pipeline(self, repo_id: str, pipeline_id: int) -> Pipeline | None:
        project = self.client.projects.get(repo_id, lazy=True)
        try:
            return self._to_pipeline(project.pipelines.get(pipeline_id))
        except GitlabGetError as exc:
            # python-gitlab wraps every failed GET in this one type, so match on the code: a
            # 401/403/5xx answering None would make an outage read as "no pipeline yet".
            if exc.response_code == 404:
                return None
            raise

    def get_latest_pipeline_for_ref(self, repo_id: str, ref: str) -> Pipeline | None:
        """The newest pipeline on ``ref`` that is not a child pipeline: a child runs on its parent's ref and commit,
        and the merge request's result is its parent's."""
        latest = self._latest_parent_pipeline(repo_id, ref)
        # The list entry already carries every field _to_pipeline reads, plus the jobs manager.
        return self._to_pipeline(latest) if latest is not None else None

    def get_latest_pipelines_for_ref(self, repo_id: str, ref: str) -> list[Pipeline]:
        """A pipeline covers the whole commit, so the branch's latest pipeline is its only CI subject's; without its
        jobs."""
        latest = self._latest_parent_pipeline(repo_id, ref)
        return [self._to_pipeline(latest, with_jobs=False)] if latest is not None else []

    def _latest_parent_pipeline(self, repo_id: str, ref: str):
        project = self.client.projects.get(repo_id, lazy=True)
        pipelines = project.pipelines.list(ref=ref, order_by="id", sort="desc", per_page=20, iterator=True)
        return next((p for p in pipelines if getattr(p, "source", None) != CHILD_PIPELINE_SOURCE), None)

    def get_merge_request_diff_stats(self, repo_id: str, merge_request_id: int) -> MergeRequestDiffStats:
        """
        Get diff statistics for a merge request by parsing the diff content.

        GitLab's MR API does not expose aggregate line counts, so stats are computed
        by parsing the unified diff. Note that GitLab may truncate diffs for very
        large MRs, so stats may be incomplete in those cases.

        Args:
            repo_id: The repository ID.
            merge_request_id: The merge request IID.

        Returns:
            The diff statistics (lines added, lines removed, files changed).
        """
        project = self.client.projects.get(repo_id, lazy=True)
        changes = project.mergerequests.get(merge_request_id, lazy=True).changes()

        if changes.get("overflow"):  # ty: ignore[missing-union-attribute]
            logger.warning("Diff changes overflow for %s!%d — stats will be incomplete", repo_id, merge_request_id)

        lines_added = 0
        lines_removed = 0
        file_changes = changes.get("changes", [])  # ty: ignore[missing-union-attribute]
        for change in file_changes:
            diff_text = change.get("diff", "")
            for line in diff_text.splitlines():
                if line.startswith("+") and not line.startswith("+++"):
                    lines_added += 1
                elif line.startswith("-") and not line.startswith("---"):
                    lines_removed += 1

        return MergeRequestDiffStats(
            lines_added=lines_added, lines_removed=lines_removed, files_changed=len(file_changes)
        )

    def get_merge_request_commits(self, repo_id: str, merge_request_id: int) -> list[MergeRequestCommit]:
        """
        Get the pre-squash commit list for a merge request, capped at 100 commits so the per-commit
        stats calls stay bounded.

        Args:
            repo_id: The repository ID.
            merge_request_id: The merge request IID.

        Returns:
            List of commits with their sha and author email.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        listing = project.mergerequests.get(merge_request_id, lazy=True).commits(per_page=MERGE_REQUEST_COMMITS_CAP)
        if (total := listing.total) is not None and total > MERGE_REQUEST_COMMITS_CAP:
            logger.warning(
                "MR %s!%d has %d commits, capping at %d", repo_id, merge_request_id, total, MERGE_REQUEST_COMMITS_CAP
            )
        return [
            MergeRequestCommit(sha=commit.id, author_email=commit.author_email or "")
            for commit in islice(listing, MERGE_REQUEST_COMMITS_CAP)
        ]

    def get_commit_line_stats(self, repo_id: str, sha: str) -> tuple[int, int]:
        """
        Get a commit's line stats, one API call.

        Args:
            repo_id: The repository ID.
            sha: The commit sha.

        Returns:
            The lines added and removed; ``(0, 0)`` when GitLab fails to return them.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        try:
            stats = project.commits.get(sha).stats or {}
        except GitlabError:
            logger.warning("Failed to fetch stats for commit %s in %s, counting zero lines", sha, repo_id)
            return 0, 0
        return stats.get("additions", 0), stats.get("deletions", 0)

    def get_bot_commit_email(self) -> str:
        """
        Return the email address DAIV uses when authoring commits on GitLab.
        """
        return self._get_commit_email()

    def get_merge_request(self, repo_id: str, merge_request_id: int) -> MergeRequest:
        """
        Get a merge request.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        mr = project.mergerequests.get(merge_request_id)
        return self._serialize_merge_request(repo_id, mr, merged=mr.state == "merged", closed=mr.state == "closed")

    def get_merged_commit(self, repo_id: str, merge_request_id: int) -> str | None:
        """``merge_commit_sha``, else ``squash_commit_sha``, else the head ``sha`` of a fast-forward merge."""
        mr = self.client.projects.get(repo_id, lazy=True).mergerequests.get(merge_request_id)
        if mr.state != "merged":
            return None
        return mr.merge_commit_sha or mr.squash_commit_sha or mr.sha

    def is_ancestor(self, repo_id: str, ancestor: str, descendant: str) -> bool:
        merge_base = self.client.projects.get(repo_id, lazy=True).repository_merge_base([ancestor, descendant])
        return merge_base.get("id") == ancestor  # ty: ignore[missing-union-attribute]

    def set_review_check(
        self, repo_id: str, merge_request_id: int, check: ReviewCheck, *, platform_id: int | None
    ) -> int | None:
        """A commit status named ``REVIEW_CHECK_NAME`` in the pipeline ``platform_id``, else in the pipeline the merge
        request shows for ``check.sha``; ``None`` when it has none. It is posted with that ``pipeline_id`` and no
        ``ref``, so GitLab answers 404 rather than create a pipeline. A 403 is :class:`ReviewCheckRefused`; a 404, a
        merge request or pipeline that is gone, is ``None``."""
        project = self.client.projects.get(repo_id, lazy=True)
        open_job = platform_id is not None
        try:
            if (
                platform_id is None
                and (platform_id := self._review_pipeline_id(project, merge_request_id, check)) is None
            ):
                return None
            statuses = project.commits.get(check.sha, lazy=True).statuses
            data: dict[str, Any] = {
                "name": REVIEW_CHECK_NAME,
                "pipeline_id": platform_id,
                "description": check.description,
            }
            if check.details_url:
                data["target_url"] = check.details_url
            if check.state == ReviewCheckState.NEUTRAL:
                self._skip_review_status(statuses, data, open_job=open_job)
            else:
                self._create_review_status(statuses, data | {"state": _REVIEW_STATUS_STATES[check.state]})
        except GitlabError as err:
            if err.response_code == 403:
                raise ReviewCheckRefused(f"GitLab refused the review check on {repo_id}: {err.response_code}") from err
            if err.response_code == 404:
                return None
            raise
        return platform_id

    def set_review_reaction(self, repo_id: str, merge_request_id: int, *, reviewing: bool) -> None:
        merge_request = self.client.projects.get(repo_id, lazy=True).mergerequests.get(merge_request_id, lazy=True)
        try:
            if reviewing:
                _create_award_emoji(merge_request, Emoji.EYES, **_REVIEW_CHECK_REQUEST)
            else:
                _delete_award_emoji(merge_request, Emoji.EYES, self.current_user.id, **_REVIEW_CHECK_REQUEST)
        except GitlabError as err:
            if err.response_code == 403:
                raise ReviewCheckRefused(f"GitLab refused the review reaction on {repo_id}: 403") from err
            raise

    def _review_pipeline_id(self, project: Project, merge_request_id: int, check: ReviewCheck) -> int | None:
        """The merge request's newest parent pipeline on ``check.sha``: its head pipeline while the head is there.
        GitLab lists them newest first, so the first page usually answers."""
        merge_request = project.mergerequests.get(merge_request_id, lazy=True)
        pipelines = merge_request.pipelines.list(iterator=True, **_REVIEW_CHECK_REQUEST)
        return next(
            (p.id for p in pipelines if p.sha == check.sha and getattr(p, "source", None) != CHILD_PIPELINE_SOURCE),
            None,
        )

    def _skip_review_status(
        self, statuses: ProjectCommitStatusManager, data: dict[str, Any], *, open_job: bool
    ) -> None:
        """End the review ``skipped``. GitLab skips only a job that has not started, so an open job is first finished
        ``success``; the skipped job then retries it. A GitLab without skipped statuses keeps a success."""
        if open_job or self._skips_unsupported:
            self._create_review_status(statuses, data | {"state": "success"})
        if self._skips_unsupported:
            return
        try:
            self._create_review_status(statuses, data | {"state": "skipped"})
        except GitlabCreateError as err:
            if err.response_code != 400:
                raise
            self._note_skips_unsupported()
            if not open_job:
                self._create_review_status(statuses, data | {"state": "success"})

    @staticmethod
    def _create_review_status(statuses: ProjectCommitStatusManager, data: dict[str, Any]) -> None:
        """Post ``data``, once more on a 409: GitLab already retried its own lock before answering it."""
        try:
            statuses.create(data, **_REVIEW_CHECK_REQUEST)
        except GitlabCreateError as err:
            if err.response_code != 409:
                raise
            statuses.create(data, **_REVIEW_CHECK_REQUEST)

    @classmethod
    def _note_skips_unsupported(cls) -> None:
        if not cls._skips_unsupported:
            cls._skips_unsupported = True
            logger.warning(
                "This GitLab rejects a skipped commit status; review checks that did not complete show success, "
                "with their outcome in the description"
            )

    def get_merge_request_note(
        self, repo_id: str, merge_request_id: int, note_id: int, *, on_diff: bool = False
    ) -> Note:
        """
        Get a note on a merge request; a diff note is read the same way.

        Args:
            repo_id: The repository ID.
            merge_request_id: The merge request IID.
            note_id: The note ID.
            on_diff: Whether the note is on the diff.

        Returns:
            The note.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        merge_request = project.mergerequests.get(merge_request_id, lazy=True)
        return Note.model_validate(merge_request.notes.get(note_id).attributes)

    def create_merge_request_note_emoji(
        self, repo_id: str, merge_request_id: int, emoji: Emoji, note_id: int, *, on_diff: bool = False
    ):
        """
        Create an emoji in a note of a merge request.

        Args:
            repo_id: The repository ID.
            merge_request_id: The merge request ID.
            emoji: The emoji name.
            note_id: The note ID.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        merge_request = project.mergerequests.get(merge_request_id, lazy=True)
        _create_award_emoji(merge_request.notes.get(note_id, lazy=True), emoji)

    def create_merge_request_inline_discussion(
        self, repo_id: str, merge_request_id: int, body: str, position: dict[str, Any]
    ) -> str:
        """
        Create an inline diff discussion on a merge request via the Python API.

        Uses python-gitlab's dict-based payload rather than the CLI so that the
        nested `position` hash (position_type, base_sha, start_sha, head_sha,
        old_path, new_path, line anchors) is serialised correctly by the library.

        Args:
            repo_id: The repository ID (slug).
            merge_request_id: The merge request IID.
            body: The discussion body text.
            position: The diff position dict accepted by the GitLab Discussions API.

        Returns:
            The created discussion ID string.
        """
        project = self.client.projects.get(repo_id, lazy=True)
        merge_request = project.mergerequests.get(merge_request_id, lazy=True)
        discussion = merge_request.discussions.create({"body": body, "position": position})
        return discussion.id

    # Merge history
    def bot_commit_names(self) -> frozenset[str]:
        return frozenset({self.current_user.username})

    def get_platform_account(self, uid: str) -> HistoryAccount | None:
        try:
            user = self.client.users.get(uid)
        except GitlabGetError as err:
            if is_refused(err):
                return None
            raise
        return HistoryAccount(
            uid=uid,
            username=user.username,
            name=user.name or "",
            email=getattr(user, "public_email", None) or "",
            is_bot=bool(getattr(user, "bot", False)),
        )

    def iter_merge_request_history(
        self, repo_id: str, *, updated_since: datetime, resume: str = ""
    ) -> Iterator[HistoryPage]:
        """Oldest update first. A walk goes on from the last update it saw, so no page is deep."""
        start: dict[str, Any] = json.loads(resume) if resume else {"after": updated_since.isoformat(), "page": 1}
        path = f"/projects/{EncodedId(repo_id)}/merge_requests"
        for page in self._walk_merge_requests(path, {}, time_field="updated_at", **start):
            items = [self._to_history_item(row) for row in page.rows]
            yield HistoryPage(
                items=items,
                resume=json.dumps(page.next) if page.next else "",
                updated_through=items[-1].updated_at if items else None,
                as_of=None if page.next else page.asked_at,
            )

    def iter_bot_merge_requests(self, *, opened_since: datetime | None = None) -> Iterator[list[tuple[str, datetime]]]:
        after = opened_since.isoformat() if opened_since else None
        query = {"author_id": self.current_user.id}
        for page in self._walk_merge_requests("/merge_requests", query, time_field="created_at", after=after, page=1):
            yield [
                (row["references"]["full"].rpartition("!")[0], datetime.fromisoformat(row["created_at"]))
                for row in page.rows
            ]

    def _walk_merge_requests(
        self, path: str, query: dict[str, Any], *, time_field: str, after: str | None, page: int
    ) -> Iterator[_ListedPage]:
        """The merge requests at ``path``, oldest ``time_field`` first. Each page starts again from the last time seen;
        when a whole page has one time, the walk reads the following pages of the same query first."""
        after_param = time_field.replace("_at", "_after")
        position: dict[str, Any] | None = {"after": after, "page": page}
        while position:
            asked_at = datetime.now(UTC)
            response = self.client.http_request(
                "get",
                path,
                query_data={
                    **query,
                    "scope": "all",
                    "state": "all",
                    "order_by": time_field,
                    "sort": "asc",
                    "per_page": HISTORY_PAGE_SIZE,
                    "page": position["page"],
                    **({after_param: position["after"]} if position["after"] else {}),
                },
            )
            rows = response.json()
            if not rows or not response.headers.get("X-Next-Page"):
                position = None
            else:
                last, since = rows[-1][time_field], position["after"]
                moved = since is None or datetime.fromisoformat(last) > datetime.fromisoformat(since)
                position = {"after": last, "page": 1} if moved else {"after": since, "page": position["page"] + 1}
            yield _ListedPage(rows=rows, next=position, asked_at=asked_at)

    def _to_history_item(self, row: dict[str, Any]) -> HistoryItem:
        state = HistoryState(row["state"]) if row["state"] in ("merged", "closed") else HistoryState.OPEN
        merged = state == HistoryState.MERGED
        assignees = [self._to_history_account(user) for user in row.get("assignees") or []]
        return HistoryItem(
            iid=row["iid"],
            title=row["title"],
            state=state,
            author=self._to_history_account(row["author"]) if row.get("author") else None,
            assignee=next((account for account in assignees if account.uid != self.bot_identity.uid), None),
            source_branch=row["source_branch"],
            target_branch=row["target_branch"],
            head_sha=row.get("sha") or "",
            merge_commit_sha=(merged and row.get("merge_commit_sha")) or "",
            squash_commit_sha=(merged and row.get("squash_commit_sha")) or "",
            opened_at=row["created_at"],
            merged_at=row.get("merged_at"),
            closed_at=row.get("closed_at"),
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _to_history_account(user: dict[str, Any]) -> HistoryAccount:
        return HistoryAccount(uid=str(user["id"]), username=user["username"], name=user.get("name") or "")

    def get_merge_request_authorship(self, repo_id: str, merge_request_id: int, *, deadline: Deadline) -> Authorship:
        path = f"/projects/{EncodedId(repo_id)}/merge_requests/{merge_request_id}/commits"
        commits: list[HistoryCommit] = []
        page: str | None = "1"
        while page:
            deadline.check()
            response = self.client.http_request("get", path, query_data={"per_page": HISTORY_PAGE_SIZE, "page": page})
            commits += [
                HistoryCommit(
                    sha=row["id"],
                    name=row.get("author_name") or "",
                    email=row.get("author_email") or "",
                    authored_at=row["authored_date"],
                    is_merge=len(row.get("parent_ids") or []) > 1,
                )
                for row in response.json()
            ]
            page = response.headers.get("X-Next-Page")
        return Authorship.of(commits, self.bot_identity)

    # User
    @cached_property
    def current_user(self) -> User:
        """
        Get the profile of the current user.

        Returns:
            The profile of the user.
        """
        self.client.auth()
        if user := self.client.user:
            return User(id=user.id, username=user.username, name=user.name)
        raise ValueError("Couldn't get current user profile")

    def _serialize_merge_request(
        self, repo_id: str, merge_request: ProjectMergeRequest, *, merged: bool = False, closed: bool = False
    ) -> MergeRequest:
        return MergeRequest(
            repo_id=repo_id,
            merge_request_id=cast("int", merge_request.get_id()),
            source_branch=merge_request.source_branch,
            target_branch=merge_request.target_branch,
            title=merge_request.title,
            description=merge_request.description or "",
            labels=merge_request.labels,
            web_url=merge_request.web_url,
            sha=merge_request.sha,
            author=User(
                id=merge_request.author.get("id"),
                username=merge_request.author.get("username"),
                name=merge_request.author.get("name"),
            ),
            draft=merge_request.work_in_progress,
            merged=merged,
            closed=closed,
            from_fork=self._is_from_fork(merge_request),
        )

    @staticmethod
    def _is_from_fork(merge_request: ProjectMergeRequest) -> bool:
        return merge_request.source_project_id != merge_request.target_project_id
