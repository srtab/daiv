from __future__ import annotations

import abc
import base64
import functools
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from functools import cached_property
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar
from urllib.parse import urlparse

from asgiref.sync import sync_to_async
from github import GithubException, RateLimitExceededException
from gitlab.exceptions import GitlabError
from pydantic import SecretStr

from codebase.base import (
    BotIdentity,
    GitPlatform,
    Issue,
    MergeRequest,
    MergeRequestCommit,
    MergeRequestDiffStats,
    Note,
    Pipeline,
    RepoAccessLevel,
    RepoMember,
    Repository,
    ReviewCheck,
    TriggeredPipeline,
    User,
)
from codebase.conf import settings
from codebase.exceptions import PlatformRateLimitedError
from core.sandbox.egress import PlatformCredential

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator
    from datetime import datetime

    from git import Repo
    from github import Github
    from gitlab import Gitlab

    from codebase.base import Authorship, Deadline, HistoryAccount, HistoryPage
    from codebase.clients.checkout import CheckoutOptions, CheckoutReport, RunRepoAccess

logger = logging.getLogger("daiv.clients")

T = TypeVar("T")

GIT_NO_PROMPT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": ""}

GIT_INHERITED_ENV = (
    "PATH",
    "HOME",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "GIT_SSL_CAINFO",
    "GIT_SSL_CAPATH",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_NOSYSTEM",
)
"""The variables of the worker's environment a git subprocess keeps, among them where git's config lives: the rest
holds DAIV's secrets."""

PLATFORM_ERRORS: tuple[type[Exception], ...] = (GitlabError, GithubException, OSError)
"""A failure of the platform rather than of DAIV: an API error, or a network one, since both SDKs transport over
``requests`` and its ``RequestException`` is an ``OSError``."""


def is_not_found(err: Exception) -> bool:
    """Whether the platform answered that what was asked for doesn't exist: GitLab's ``response_code`` and GitHub's
    ``status`` are both 404."""
    return 404 in (getattr(err, "response_code", None), getattr(err, "status", None))


def is_refused(err: Exception) -> bool:
    """Whether the platform answered that what was asked for doesn't exist or isn't DAIV's to read (403 or 404), its
    rate limit aside."""
    return not is_rate_limited(err) and bool(
        {403, 404} & {getattr(err, "response_code", None), getattr(err, "status", None)}
    )


def is_rate_limited(err: Exception) -> bool:
    """Whether the platform refused the call for its rate limit; GitHub does so with a 403 as well as a 429."""
    if isinstance(err, PlatformRateLimitedError | RateLimitExceededException):
        return True
    return 429 in (getattr(err, "response_code", None), getattr(err, "status", None))


def is_transient_platform_error(exc: BaseException) -> bool:
    """True for an anticipated GitLab/GitHub outage rather than a bug in how we call it.

    Callers that poll on a schedule log a transient failure at WARNING without a traceback, so an
    hours-long platform outage does not mint one Sentry error per sweep — the same split
    ``is_transient_bus_error`` draws. Auth (401/403) counts as transient: DAIV's project-scoped
    tokens are ephemeral and expire mid-watch by design.
    """
    transient_status = {401, 403, 408, 429, 500, 502, 503, 504}
    if isinstance(exc, GithubException):
        return exc.status in transient_status
    if isinstance(exc, GitlabError):
        return exc.response_code in transient_status
    # Both clients transport over ``requests``, whose RequestException is an OSError.
    return isinstance(exc, OSError)


def platform_error_text(err: BaseException) -> str:
    """What the platform said, for a log. A GitHub error's own text holds the whole answer, which for a GraphQL query
    that failed in part is the data it did give, with people's names and addresses."""
    if not isinstance(err, GithubException):
        return str(err)
    data = err.data if isinstance(err.data, dict) else {}
    errors = [error for error in data.get("errors") or [] if isinstance(error, dict)]
    said = [err.message or data.get("message"), *(error.get("message") for error in errors)]
    return " ".join([str(err.status), *(text for text in dict.fromkeys(said) if text)])


class Emoji(StrEnum):
    THUMBSUP = "thumbsup"
    EYES = "eyes"


@dataclass(frozen=True)
class CommentThread:
    """The thread a merge request comment answers in. ``id`` is GitLab's discussion id, or the id of GitHub's first
    comment in it. GitHub threads diff comments only, so a reply there to a conversation comment is a new comment."""

    id: str
    on_diff: bool = False


class WebhookSetupResult(StrEnum):
    CREATED = "created"
    UPDATED = "updated"
    SKIPPED = "skipped"


def _basic_oauth2(token: str) -> str:
    """Build the ``Basic base64("oauth2:<token>")`` credential DAIV presents for git-over-HTTPS.

    Single source of truth for both transport paths — the egress-proxy-injected header
    (:class:`GitEgressCredential`) and the local-mode clone/subprocess env header
    (:class:`GitAuthEnv`) — so the remote always sees the identical credential shape (the security
    invariant those two carry) rather than two hand-written copies that could drift."""
    encoded = base64.b64encode(f"oauth2:{token}".encode()).decode()
    return f"Basic {encoded}"


@dataclass(frozen=True)
class GitEgressCredential(PlatformCredential):
    """Egress-proxy contribution for a repo's git platform: which host to allow and the
    ``Authorization`` header to inject so git-over-HTTPS in the sandbox is authenticated.

    The injected header is the sandbox's *only* git credential — the seeded clone carries none
    (see :class:`GitAuthEnv`). ``value`` is ``None`` when no token was provisioned — either the
    platform needs none (e.g. SWE eval's public repos) or one was required but could not be minted.
    The host is still returned so reachability works; auth, if required, then fails at the git
    layer."""

    @classmethod
    def for_token(cls, *, host: str, token: str | None, path: str = "") -> GitEgressCredential:
        """Build a credential injecting ``Authorization: Basic base64("oauth2:<token>")``.
        ``value`` is ``None`` when ``token`` is falsy; ``path`` is the clone URL's path."""
        return cls(host=host, value=SecretStr(_basic_oauth2(token)) if token else None, path=path)


@dataclass(frozen=True)
class GitAuthEnv:
    """A credential + prompt-disabling environment overlay for git-over-HTTPS, carried without the
    token ever touching argv (``ps``-visible) or ``.git/config`` (which is seeded into the sandbox).

    The credential is held in :class:`~pydantic.SecretStr` — like the sibling
    :class:`GitEgressCredential` — so it never appears verbatim in a ``repr``, a log line, or a
    Sentry stack-local; the plaintext is materialised only by :meth:`as_env`, which callers invoke at
    the innermost subprocess/clone boundary. Build via :meth:`for_token`.
    """

    config_key: str
    """The ``http.<origin>.extraheader`` config key. Keeps the clone URL's scheme and port because
    git matches ``http.<url>.*`` by prefix: a mismatch would silently send no credential."""

    header: SecretStr
    """The ``Authorization: Basic base64("oauth2:<token>")`` header value — the same shape the egress
    proxy injects (see :meth:`GitEgressCredential.for_token`)."""

    @classmethod
    def for_token(cls, clone_url: str, token: str) -> GitAuthEnv:
        """Build the overlay for ``clone_url``'s origin authenticated with ``token``.

        Args:
            clone_url: The repository's credential-less HTTP(S) clone URL.
            token: The token to authenticate with.
        """
        parsed = urlparse(clone_url)
        return cls(
            config_key=f"http.{parsed.scheme}://{parsed.netloc}/.extraheader",
            header=SecretStr(f"Authorization: {_basic_oauth2(token)}"),
        )

    def as_env(self) -> dict[str, str]:
        """Materialise the overlay as git subprocess environment variables (plaintext credential).

        ``GIT_CONFIG_{COUNT,KEY_0,VALUE_0}`` apply the command-scoped ``extraheader``.
        ``GIT_TERMINAL_PROMPT=0`` **and** ``GIT_ASKPASS=""`` together disable every prompt path so a
        *rejected* credential fails fast with ``could not read Username`` — one of
        :func:`codebase.utils.is_git_auth_error_text`'s markers, so the clone-retry self-heal and
        push-failure classifier keep recognising auth errors. Both are needed: with only
        ``GIT_TERMINAL_PROMPT=0`` git still falls back to an inherited ``SSH_ASKPASS`` GUI helper and
        hangs; the empty ``GIT_ASKPASS`` is non-null (short-circuiting that fallback chain) yet empty
        (so nothing is executed), leaving only the disabled terminal prompt.
        """
        return {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": self.config_key,
            "GIT_CONFIG_VALUE_0": self.header.get_secret_value(),
            **GIT_NO_PROMPT_ENV,
        }

    def scrub(self, text: str) -> str:
        """``text`` without the credential, in either form it travels in."""
        encoded = self.header.get_secret_value().rpartition(" ")[2]
        token = base64.b64decode(encoded).decode().partition(":")[2]
        return text.replace(encoded, "***").replace(token, "***")


class RepoClient(abc.ABC):
    """
    Abstract class for repository clients.
    """

    client: Github | Gitlab
    git_platform: GitPlatform
    reacts_while_reviewing: ClassVar[bool] = False
    """Whether :meth:`set_review_reaction` marks merge requests; a platform whose merge request page lists the review
    check needs no reaction."""

    # Repository
    @abc.abstractmethod
    def get_repository(self, repo_id: str) -> Repository:
        pass

    @abc.abstractmethod
    def list_repositories(
        self, search: str | None = None, topics: list[str] | None = None, limit: int | None = None
    ) -> list[Repository]:
        """List repositories the bot can access, at most one entry per slug.

        Callers treat the result as a set keyed on ``slug`` — the access-sync task upserts it in a
        single ``ON CONFLICT`` statement (which rejects a duplicate conflict target) and other
        callers act once per repo. A listing that can surface the same repo twice (e.g. GitLab's
        iterator ordered by the mutable ``last_activity_at``) must dedupe before returning.
        """

    @abc.abstractmethod
    def get_repository_languages(self, repo_id: str) -> dict[str, float]:
        """Share of the repository's code per language, as percentages rounded to one decimal; ``{}`` when none."""

    @abc.abstractmethod
    def list_repository_members(self, repo_id: str) -> list[RepoMember]:
        """
        List members of a repository with their normalized access level.

        Includes inherited/shared-group members (GitLab) and org/team collaborators
        (GitHub). Members below READ tier are omitted.

        Args:
            repo_id: The repository ID.

        Returns:
            The list of members holding at least READ access.
        """
        pass

    @staticmethod
    def _dedupe_members(members: Iterable[RepoMember]) -> list[RepoMember]:
        """Collapse duplicate uids to one entry each, keeping the highest tier.

        A user can surface more than once in a platform member listing (GitLab: direct +
        inherited + shared-group grants). The sync task relies on ``(provider, uid, repo_id)``
        uniqueness, so each client passes its mapped members through this before returning.
        With only READ/WRITE tiers, "overwrite whenever the new grant is WRITE" keeps the
        highest regardless of iteration order.
        """
        deduped: dict[str, RepoMember] = {}
        for member in members:
            existing = deduped.get(member.uid)
            if existing is None or member.access_level == RepoAccessLevel.WRITE:
                deduped[member.uid] = member
        return list(deduped.values())

    @abc.abstractmethod
    def is_branch_protected(self, repo_id: str, branch: str) -> bool:
        """
        Return whether ``branch`` is protected on the remote (covers both exact-name
        and wildcard protection rules — the platform branch resource resolves them).

        Args:
            repo_id: The repository ID.
            branch: The branch name to check.

        Returns:
            ``False`` only when the branch exists and is confirmed unprotected; a failed check is ``True``.
        """
        pass

    @abc.abstractmethod
    def list_branches(self, repo_id: str, search: str | None = None, limit: int = 20) -> list[str]:
        """
        Return up to ``limit`` branch names for ``repo_id``.

        If ``search`` is provided, branches are filtered case-insensitively by substring.
        Platforms that support server-side search use it; others filter client-side.
        """
        pass

    @abc.abstractmethod
    def get_repository_file(self, repo_id: str, file_path: str, ref: str) -> str | None:
        """The file's text, or None when it doesn't exist; raises UnicodeDecodeError when it isn't UTF-8 text."""

    @abc.abstractmethod
    def set_repository_webhooks(
        self,
        repo_id: str,
        url: str,
        push_events_branch_filter: str | None = None,
        enable_ssl_verification: bool = True,
        secret_token: str | None = None,
        update: bool = False,
    ) -> WebhookSetupResult:
        pass

    @abc.abstractmethod
    @contextmanager  # ty: ignore[deprecated]
    def load_repo(self, repository: Repository, sha: str) -> Iterator[Repo]:
        pass

    def complete_checkout(
        self,
        repo: Repo,
        repository: Repository,
        options: CheckoutOptions,
        access: RunRepoAccess,
        *,
        parent_base_branch: str = "",
    ) -> CheckoutReport:
        """Check out ``repo``'s submodules and fetch its LFS content, as ``options`` asks; see
        :class:`~codebase.clients.checkout.RepoCheckout`. Blocking: call it from a worker thread."""
        from codebase.clients.checkout import RepoCheckout

        protocol = urlparse(repository.clone_url).scheme or "https"
        return RepoCheckout(self, options=options, access=access, allowed_protocol=protocol).complete(
            repo, repository, parent_base_branch=parent_base_branch
        )

    def download_lfs(self, repo: Repo, repository: Repository, report: CheckoutReport) -> CheckoutReport:
        """Download the LFS content ``report``'s completion deferred; see
        :meth:`~codebase.clients.checkout.RepoCheckout.download_lfs`. Blocking: call it from a worker thread."""
        from codebase.clients.checkout import DENY_ALL, RepoCheckout

        protocol = urlparse(repository.clone_url).scheme or "https"
        # No submodule walk runs here, so no access check is ever asked.
        checkout = RepoCheckout(self, options=report.options, access=DENY_ALL, allowed_protocol=protocol)
        return checkout.download_lfs(repo, repository, report)

    def with_git_auth(
        self, repository: Repository, operation: Callable[[GitAuthEnv | None], T], *, scoped_only: bool = False
    ) -> T:
        """Run ``operation`` with a credential for ``repository``'s git-over-HTTPS, minted now.

        ``scoped_only`` refuses any credential that reaches beyond ``repository``: a failed mint raises instead. GitLab
        overrides this to wait out its token propagation lag and heal a dead cached token."""
        return operation(self.get_git_auth_env(repository, scoped_only=scoped_only))

    def probe_branch(self, repository: Repository, branch: str) -> bool:
        """Whether ``branch`` exists on the remote, asked without cloning, and ready for the sandbox to fetch with
        the credential :meth:`get_git_egress_credential` gives it, as :meth:`load_repo` would leave it.

        ``False`` also when the client cannot tell: the caller then clones, which settles it. Base default: always
        ``False``."""
        return False

    def get_git_egress_credential(
        self, repository: Repository, *, scoped_only: bool = False
    ) -> GitEgressCredential | None:
        """Egress allow-rule + credential for this repo's git platform, or ``None`` for platforms
        that need none. Resolved per run because the host is repo-derived and the token is
        short-lived — never stored on the environment.

        The shared shape lives here — derive the host from the clone URL, then build a
        ``Basic oauth2:<token>`` credential. Platforms supply only the token via
        :meth:`_git_egress_token` (overriding this method is unnecessary). ``scoped_only`` is
        :meth:`with_git_auth`'s."""
        parsed = urlparse(repository.clone_url)
        if not parsed.hostname:
            return None
        return GitEgressCredential.for_token(
            host=parsed.hostname, token=self._git_egress_token(repository, scoped_only=scoped_only), path=parsed.path
        )

    def _git_egress_token(self, repository: Repository, *, scoped_only: bool = False) -> str | None:
        """Short-lived token authenticating git-over-HTTPS for this repo's platform, or ``None`` for
        platforms that need no credential (host-only reachability). Overridden by GitLab/GitHub."""
        return None

    def push_uses_ephemeral_token(self, repository: Repository) -> bool:
        """True when the git push authenticates with a short-lived, project-scoped token, and the token's bot
        cannot read other projects — so the resulting pipeline cannot resolve cross-project CI
        includes and must be re-triggered as the bot user. Base default: ``False``."""
        return False

    def ci_config_file(self, repo_id: str) -> str | None:
        """The repository path of the project's CI config, which is what could include configs the ephemeral
        token's bot cannot read, or ``None`` when its CI may come from outside the repository. GitLab-only, like
        :meth:`trigger_merge_request_pipeline`: the publish path asks only when :meth:`push_uses_ephemeral_token`
        is true."""
        raise NotImplementedError

    def trigger_merge_request_pipeline(
        self, repo_id: str, merge_request_id: int, expected_sha: str | None = None
    ) -> TriggeredPipeline:
        """Create a CI pipeline for the merge request as the bot user, so it runs with the
        bot user's permissions (e.g. reading private cross-project CI includes). GitLab-only
        capability: the publish path calls this only when :meth:`push_uses_ephemeral_token` is true,
        so reaching the base implementation means a mis-wired caller, not a supported no-op.

        ``expected_sha`` is the sha the caller just pushed, for platforms that must wait for it to
        become the merge request's head before the pipeline resolves to the right commit. Passing
        ``None`` (nothing to wait for) must answer ``head_synced=False``: the commit is unverified,
        which is not the same as verified-and-wrong but is equally not a confirmed success.

        Raises :class:`~codebase.exceptions.PipelineRefusedError` when the project's CI rules run no
        merge-request pipeline."""
        raise NotImplementedError

    def trigger_branch_pipeline(self, repo_id: str, branch: str, expected_sha: str | None = None) -> TriggeredPipeline:
        """Create a CI pipeline on ``branch``'s head as the bot user: the fallback for a project whose CI
        rules refuse a merge-request pipeline. GitLab-only, like :meth:`trigger_merge_request_pipeline`, with the
        same ``expected_sha`` contract and the same :class:`~codebase.exceptions.PipelineRefusedError`."""
        raise NotImplementedError

    def get_pipeline(self, repo_id: str, pipeline_id: int) -> Pipeline | None:
        """Read one pipeline with its jobs. ``None`` when it no longer exists."""
        raise NotImplementedError

    def get_latest_pipeline_for_ref(self, repo_id: str, ref: str) -> Pipeline | None:
        """Most recent pipeline for a branch, with its jobs. ``None`` when the branch has none."""
        raise NotImplementedError

    def get_latest_pipelines_for_ref(self, repo_id: str, ref: str) -> list[Pipeline]:
        """The most recent pipeline of each CI subject on a branch, without its jobs (``get_pipeline`` reads them):
        GitLab's one pipeline per commit, or the newest run of each GitHub workflow on the branch's head commit. Empty
        when the branch has none."""
        raise NotImplementedError

    def get_git_auth_env(self, repository: Repository, *, scoped_only: bool = False) -> GitAuthEnv | None:
        """Per-invocation credential overlay for *local-mode* git network operations
        (push/fetch/ls-remote), or ``None`` for platforms whose remotes need no credential
        (e.g. SWE eval's public repos).

        The clone persists no credential (see :class:`GitAuthEnv`), so sandbox-disabled runs must
        overlay it on each git subprocess instead. Resolved at call time — the token is short-lived,
        so it is minted/fetched per publish rather than pinned at clone time. A ``None`` return also
        covers the case where a credential *was* required but could not be minted; the debug log
        distinguishes that from the no-credential-needed case. ``scoped_only`` is :meth:`with_git_auth`'s."""
        token = self._git_egress_token(repository, scoped_only=scoped_only)
        if not token:
            logger.debug(
                "No git credential resolved for %s; local-mode git will run unauthenticated "
                "(expected for public-repo platforms, otherwise a token could not be minted)",
                repository.slug,
            )
            return None
        return GitAuthEnv.for_token(repository.clone_url, token)

    # Issue
    @abc.abstractmethod
    def get_issue(self, repo_id: str, issue_id: int) -> Issue:
        pass

    @abc.abstractmethod
    def create_issue(self, repo_id: str, title: str, description: str, labels: list[str] | None = None) -> int:
        """
        Create an issue in a repository.

        Args:
            repo_id: The repository ID.
            title: The issue title.
            description: The issue description.
            labels: Optional list of labels to apply to the issue.

        Returns:
            The created issue IID (GitLab) or number (GitHub).
        """
        pass

    @abc.abstractmethod
    def get_issue_note(self, repo_id: str, issue_id: int, note_id: int) -> Note:
        pass

    @abc.abstractmethod
    def get_issue_labeler(self, repo_id: str, issue_id: int, labels: Collection[str]) -> User | None:
        """The account that last added one of ``labels`` to the issue, matched ignoring case; ``None`` when none did."""

    @abc.abstractmethod
    def create_issue_comment(
        self, repo_id: str, issue_id: int, body: str, reply_to_id: str | None = None
    ) -> str | None:
        pass

    @abc.abstractmethod
    def create_issue_emoji(self, repo_id: str, issue_id: int, emoji: Emoji, note_id: int | None = None):
        """React on an issue, or on one of its notes when `note_id` is given.

        Idempotent: a reaction this user already made is not an error.
        """

    @abc.abstractmethod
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
        pass

    # Merge request
    @abc.abstractmethod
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
        """Create the merge request for ``source_branch`` or update the existing one.

        May raise :class:`~codebase.exceptions.MergeRequestBranchNotVisibleError` when the branch is
        confirmed pushed but the platform will not open the MR within the retry budget (a transient
        post-push visibility lag); callers degrade to "branch pushed, MR pending" rather than failing.
        """

    @abc.abstractmethod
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
        pass

    @abc.abstractmethod
    def create_merge_request_comment(
        self, repo_id: str, merge_request_id: int, body: str, reply_to: CommentThread | None = None
    ) -> str | None:
        pass

    @abc.abstractmethod
    def get_merge_request_diff_stats(self, repo_id: str, merge_request_id: int) -> MergeRequestDiffStats:
        """
        Get diff statistics for a merge request.

        Args:
            repo_id: The repository ID.
            merge_request_id: The merge request IID (GitLab) or number (GitHub).

        Returns:
            The diff statistics (lines added, lines removed, files changed).
        """
        pass

    @abc.abstractmethod
    def get_merge_request_commits(self, repo_id: str, merge_request_id: int) -> list[MergeRequestCommit]:
        """
        Get the pre-squash commit list for a merge request.

        The platform API retains commits even after the source branch is deleted
        or squash-merged, making this reliable for attribution.

        Note: GitHub limits the commits endpoint to 250 per PR; GitLab results are
        capped at 100, which also bounds the per-commit calls of :meth:`get_commit_line_stats`.

        Args:
            repo_id: The repository ID.
            merge_request_id: The merge request IID (GitLab) or number (GitHub).

        Returns:
            List of commits with their sha and author email.
        """
        pass

    @abc.abstractmethod
    def get_commit_line_stats(self, repo_id: str, sha: str) -> tuple[int, int]:
        """
        Get a commit's line stats, one API call.

        Args:
            repo_id: The repository ID.
            sha: The commit sha.

        Returns:
            The lines added and removed; ``(0, 0)`` when the platform fails to return them.
        """
        pass

    @abc.abstractmethod
    def get_bot_commit_email(self) -> str:
        """
        Return the email address DAIV uses when authoring commits.

        Returns:
            The bot's commit email address.
        """
        pass

    @abc.abstractmethod
    def get_merge_request(self, repo_id: str, merge_request_id: int) -> MergeRequest:
        pass

    @abc.abstractmethod
    def get_merged_commit(self, repo_id: str, merge_request_id: int) -> str | None:
        """The commit a merged merge request produced on its target branch: the merge commit, the squash commit, or
        for a fast-forward or rebase merge its last commit. ``None`` while it is not merged."""

    @abc.abstractmethod
    def is_ancestor(self, repo_id: str, ancestor: str, descendant: str) -> bool:
        """Whether ``descendant`` contains ``ancestor`` (the same commit counts)."""

    @abc.abstractmethod
    def get_merge_request_by_branches(self, repo_id: str, source_branch: str) -> MergeRequest | None:
        """
        Return the open merge request whose source branch is ``source_branch`` (regardless of its
        target branch), or ``None``. When several open MRs share the source branch, the oldest is
        returned so the choice is deterministic.

        Args:
            repo_id: The repository ID.
            source_branch: The source branch.

        Returns:
            The oldest open MR with this source branch, or ``None`` if none exist.
        """
        pass

    @abc.abstractmethod
    def get_merge_request_note(
        self, repo_id: str, merge_request_id: int, note_id: int, *, on_diff: bool = False
    ) -> Note:
        """`note_id` names a conversation comment, or with `on_diff` a comment on the diff, as for
        `create_merge_request_note_emoji`."""

    @abc.abstractmethod
    def set_review_check(
        self, repo_id: str, merge_request_id: int, check: ReviewCheck, *, platform_id: int | None
    ) -> int | None:
        """Create DAIV's review check on ``check.sha``, or update the one ``platform_id`` names.

        Returns the ``platform_id`` to pass next time, or ``None`` when there is nowhere to put it:
        on GitLab, the merge request has no pipeline for ``check.sha``, or it or that pipeline is gone.
        Raises ``ReviewCheckRefused`` when the platform refuses DAIV (no permission), and lets other
        platform errors (``PLATFORM_ERRORS``) propagate for a retry.
        """

    def set_review_reaction(self, repo_id: str, merge_request_id: int, *, reviewing: bool) -> None:
        """Put DAIV's eyes on the merge request while ``reviewing``, else take them off; idempotent either way. Called
        only where :attr:`reacts_while_reviewing`. Raises ``ReviewCheckRefused`` when the platform refuses DAIV, and
        lets other platform errors (``PLATFORM_ERRORS``) propagate."""
        raise NotImplementedError

    @abc.abstractmethod
    def create_merge_request_note_emoji(
        self, repo_id: str, merge_request_id: int, emoji: Emoji, note_id: int, *, on_diff: bool = False
    ):
        """React on a merge request note. Idempotent, as for `create_issue_emoji`.

        `on_diff` says `note_id` names a comment on a diff line, which GitHub addresses apart from conversation
        comments.
        """

    # Implemented only on GitLab for now.
    def create_merge_request_inline_discussion(
        self, repo_id: str, merge_request_id: int, body: str, position: dict[str, Any]
    ) -> str:
        """
        Create an inline diff discussion on a merge request anchored to a specific diff position.

        This is a separate method from `create_merge_request_comment` because the `position` hash
        requires nested key encoding that the python-gitlab CLI does not support.

        Args:
            repo_id: The repository ID.
            merge_request_id: The merge request IID.
            body: The discussion body text.
            position: The diff position dict with keys such as position_type, base_sha, start_sha,
                head_sha, old_path, new_path, old_line, new_line.

        Returns:
            The created discussion ID.

        Raises:
            NotImplementedError: If the platform does not support inline MR diff discussions.
        """
        raise NotImplementedError(f"{self.__class__.__name__} does not support inline MR diff discussions")

    # Merge history
    @abc.abstractmethod
    def iter_merge_request_history(
        self, repo_id: str, *, updated_since: datetime, resume: str = ""
    ) -> Iterator[HistoryPage]:
        """The repository's merge requests in every state updated since ``updated_since``, one platform call a page.

        Args:
            repo_id: The repository's path.
            updated_since: Where a new walk starts.
            resume: The last saved page's ``resume``, to go on with its walk; opaque to the caller.
        """

    @abc.abstractmethod
    def get_merge_request_authorship(self, repo_id: str, merge_request_id: int, *, deadline: Deadline) -> Authorship:
        """Who committed to a merge request, from all of its commits.

        Raises:
            TurnOver: ``deadline`` passed before the last call.
        """

    @abc.abstractmethod
    def bot_commit_names(self) -> frozenset[str]:
        """The author names DAIV commits under."""

    @abc.abstractmethod
    def iter_bot_merge_requests(self, *, opened_since: datetime | None = None) -> Iterator[list[tuple[str, datetime]]]:
        """Pages of the repository path and opening time of each merge request the bot user opened, oldest first, one
        platform call a page."""

    @abc.abstractmethod
    def get_platform_account(self, uid: str) -> HistoryAccount | None:
        """The account ``uid`` with its bot flag and public email, or ``None`` when the platform answers 404. A 403
        raises, since the account can still be there."""

    @cached_property
    def bot_identity(self) -> BotIdentity:
        """How the merge history recognizes the bot user; read from the platform once per client."""
        return BotIdentity(
            uid=str(self.current_user.id), email=self.get_bot_commit_email(), names=self.bot_commit_names()
        )

    # User
    @abc.abstractmethod
    @cached_property
    def current_user(self) -> User:
        pass

    # Factory
    @staticmethod
    @functools.cache
    def create_instance() -> RepoClient:
        """
        Get the client of the configured git platform (``CODEBASE_CLIENT``).

        Cached, so one instance serves the whole process, concurrently from any thread.

        Returns:
            The repository client instance.
        """
        return RepoClient._build_instance()

    @staticmethod
    def create_no_wait_instance() -> RepoClient:
        """
        Get a new client of the configured git platform whose calls give up after 10 seconds, and never retry or wait
        for a rate limit.
        """
        return RepoClient._build_instance(no_wait=True)

    @staticmethod
    def _build_instance(*, no_wait: bool = False) -> RepoClient:
        from .github import GitHubClient
        from .github.utils import get_github_integration
        from .gitlab import GitLabClient

        if settings.CLIENT == GitPlatform.GITLAB:
            assert settings.GITLAB_AUTH_TOKEN is not None, "GitLab auth token is not set"

            return GitLabClient(
                auth_token=settings.GITLAB_AUTH_TOKEN.get_secret_value(),
                url=settings.GITLAB_URL and str(settings.GITLAB_URL) or None,  # ty: ignore[invalid-argument-type]
                no_wait=no_wait,
            )

        assert settings.GITHUB_PRIVATE_KEY is not None, "GitHub private key is not set"
        assert settings.GITHUB_APP_ID is not None, "GitHub app ID is not set"
        assert settings.GITHUB_INSTALLATION_ID is not None, "GitHub installation ID is not set"

        return GitHubClient(
            integration=get_github_integration(no_wait=no_wait), installation_id=settings.GITHUB_INSTALLATION_ID
        )


async def aget_open_merge_request(
    client: RepoClient, repo_id: str, source_branch: str, *, strict: bool = False
) -> MergeRequest | None:
    """The open merge request from ``source_branch``, or ``None`` when there is none or the platform failed.

    Best-effort: a platform error (:data:`PLATFORM_ERRORS`) is logged and reads as no merge request, so the caller
    carries on and the publisher opens one if it must. With ``strict`` it raises instead, for a caller that would
    otherwise open a second merge request beside the one it couldn't see. Anything else is a bug and propagates.
    """
    try:
        return await sync_to_async(client.get_merge_request_by_branches)(repo_id, source_branch)
    except PLATFORM_ERRORS:
        if strict:
            raise
        logger.exception("Failed to look up the open merge request for %s on %s", repo_id, source_branch)
        return None
