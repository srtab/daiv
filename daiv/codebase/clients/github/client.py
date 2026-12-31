from __future__ import annotations

import json
import logging
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any

from git import GitCommandError, Repo
from github import Consts, Github, GithubIntegration, Installation
from github.GithubException import GithubException, UnknownObjectException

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
    NoteableType,
    NoteType,
    Pipeline,
    RepoAccessLevel,
    RepoMember,
    Repository,
    ReviewCheck,
    ReviewCheckState,
    User,
)
from codebase.clients import RepoClient
from codebase.clients.base import CommentThread, Emoji, GitAuthEnv, T, WebhookSetupResult, is_not_found, is_refused
from codebase.exceptions import CloneRefNotFoundError, PlatformRateLimitedError, ReviewCheckRefused
from codebase.utils import is_git_ref_not_found_text
from core.constants import REVIEW_CHECK_NAME, has_bot_label

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Iterator

    from github.IssueComment import IssueComment
    from github.PullRequest import PullRequest
    from github.PullRequestComment import PullRequestComment
    from github.WorkflowRun import WorkflowRun

    from codebase.base import Deadline

logger = logging.getLogger("daiv.clients")

HISTORY_PAGE_SIZE = 50
SEARCH_PAGE_SIZE = 100
# What the history sync leaves of the hourly GraphQL points, for runs.
GRAPHQL_POINTS_KEPT = 500

# GitHub fails the whole query for a field the app may not read, so it asks for no account's ``email``. A ``first`` on
# ``parents`` would make the query cost about 50 times as much.
_COMMITS_FIELDS = """
  pageInfo { hasNextPage endCursor }
  nodes { commit {
    oid authoredDate parents { totalCount }
    author { name email user { databaseId login name } }
  } }
"""
_HISTORY_QUERY = f"""
query($owner: String!, $name: String!, $size: Int!, $cursor: String) {{
  rateLimit {{ remaining }}
  repository(owner: $owner, name: $name) {{
    pullRequests(first: $size, after: $cursor, orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{
        number title state createdAt mergedAt closedAt updatedAt headRefName baseRefName headRefOid
        mergeCommit {{ oid }}
        author {{
          __typename login
          ... on User {{ databaseId name }}
          ... on Bot {{ databaseId }}
          ... on Mannequin {{ databaseId }}
          ... on Organization {{ databaseId name }}
        }}
        assignees(first: 10) {{ nodes {{ databaseId login name }} }}
        commits(first: 100) {{{_COMMITS_FIELDS}}}
      }}
    }}
  }}
}}
"""
_COMMITS_QUERY = f"""
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {{
  rateLimit {{ remaining }}
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $number) {{ commits(first: 100, after: $cursor) {{{_COMMITS_FIELDS}}} }}
  }}
}}
"""

EMOJI_MAP = {Emoji.THUMBSUP: "+1", Emoji.EYES: "eyes"}

_GITHUB_CONCLUSION_TO_STATUS = {
    "success": "success",
    "neutral": "success",
    "failure": "failed",
    "timed_out": "failed",
    "cancelled": "canceled",
    "stale": "canceled",
    "skipped": "skipped",
    "action_required": "manual",
}

_CHECK_RUN_FIELDS: dict[ReviewCheckState, dict[str, Any]] = {
    ReviewCheckState.QUEUED: {"status": "queued"},
    ReviewCheckState.IN_PROGRESS: {"status": "in_progress"},
    ReviewCheckState.SUCCESS: {"status": "completed", "conclusion": "success"},
    ReviewCheckState.NEUTRAL: {"status": "completed", "conclusion": "neutral"},
}


def github_conclusion_to_status(conclusion: str | None) -> str:
    """Translate a GitHub Actions conclusion into the platform-neutral job/pipeline status.

    An unknown conclusion maps to ``canceled`` so a vocabulary GitHub adds later reads as
    unjudgeable rather than green.
    """
    if conclusion is None:
        return "running"
    return _GITHUB_CONCLUSION_TO_STATUS.get(conclusion, "canceled")


class GitHubClient(RepoClient):
    """
    GitHub client to interact with GitHub repositories.
    """

    client: Github  # ty: ignore[incompatible-mutable-override]
    client_installation: Installation.Installation
    git_platform = GitPlatform.GITHUB

    def __init__(self, integration: GithubIntegration, installation_id: int):
        self._integration = integration
        self._graphql_points: int | None = None
        self.client_installation = integration.get_app_installation(installation_id)
        self.client = self.client_installation.get_github_for_installation()

    @property
    def _bot_login(self) -> str:
        return f"{self.client_installation.app_slug}[bot]"

    def _configure_commit_identity(self, repo: Repo) -> None:
        """
        Configure repository-local git identity to match the GitHub App bot user.
        """
        bot_login = self._bot_login
        bot_user_id = self.current_user.id
        bot_email = f"{bot_user_id}+{bot_login}@users.noreply.github.com"

        with repo.config_writer() as writer:
            writer.set_value("user", "name", bot_login)
            writer.set_value("user", "email", bot_email)

    # Repository
    def get_repository(self, repo_id: str) -> Repository:
        """
        Get a repository.

        Args:
            repo_id: The repository's path or numeric ID.

        Returns:
            The repository object.
        """
        repo = self.client.get_repo(int(repo_id) if repo_id.isdigit() else repo_id)
        return Repository(
            pk=repo.id,
            slug=repo.full_name,
            name=repo.name,
            clone_url=repo.clone_url,
            html_url=repo.html_url,
            default_branch=repo.default_branch,
            git_platform=self.git_platform,
            topics=repo.topics,
            activity_at=repo.pushed_at,
        )

    def list_repositories(
        self, search: str | None = None, topics: list[str] | None = None, limit: int | None = None
    ) -> list[Repository]:
        """
        List all repositories.

        Args:
            search: The search query (in-memory name/slug match).
            topics: The topics to filter the repositories.
            limit: Maximum number of repositories to return. None means no limit.

        Returns:
            The list of repositories.
        """
        # No dedup pass (cf. the GitLab client): get_repos() lists the installation's repositories
        # without a mutable-key ordering, so it has no structural source of duplicate slugs.
        repos: list[Repository] = []
        for repo in self.client_installation.get_repos():
            if topics is not None and not any(topic in repo.topics for topic in topics):
                continue
            repos.append(
                Repository(
                    pk=repo.id,
                    slug=repo.full_name,
                    name=repo.name,
                    default_branch=repo.default_branch,
                    git_platform=self.git_platform,
                    topics=repo.topics,
                    clone_url=repo.clone_url,
                    html_url=repo.html_url,
                    activity_at=repo.pushed_at,
                )
            )
            # Break early only when no search filter needs full scan
            if limit is not None and search is None and len(repos) >= limit:
                break
        if search:
            search_lower = search.lower()
            repos = [r for r in repos if search_lower in r.name.lower() or search_lower in r.slug.lower()]
            if limit is not None:
                repos = repos[:limit]
        return repos

    def get_repository_languages(self, repo_id: str) -> dict[str, float]:
        """GitHub reports bytes per language; converted to percentages of the total.

        Only a 404 means there are no languages to report: GitHub also answers 403 for rate limits.

        PyGithub can return byte counts as numeric strings instead of integers, and may include
        stray non-numeric entries (e.g. a ``url`` key); coerce numeric values and drop the rest
        before summing so the sync does not crash.
        """
        try:
            byte_counts = self.client.get_repo(repo_id, lazy=True).get_languages()
        except GithubException as exc:
            if is_not_found(exc):
                return {}
            raise
        counts: dict[str, float] = {}
        for name, count in byte_counts.items():
            try:
                counts[name] = float(count)
            except TypeError, ValueError:
                continue
        total = sum(counts.values())
        if not total:
            return {}
        return {name: round(count * 100 / total, 1) for name, count in counts.items()}

    def list_repository_members(self, repo_id: str) -> list[RepoMember]:
        """
        List repository collaborators (direct, team and org grants combined) with their
        effective permission normalized to :class:`RepoAccessLevel`.

        Collaborators are deduplicated by uid, keeping the highest level, so a user surfaced
        through more than one grant never violates the ``(provider, uid, repo_id)`` uniqueness
        the sync task relies on.

        Args:
            repo_id: The repository ID.

        Returns:
            The list of members holding at least READ access, one entry per user.
        """
        repo = self.client.get_repo(repo_id, lazy=True)
        members: list[RepoMember] = []
        for collaborator in repo.get_collaborators():
            permissions = collaborator.permissions
            # bool() guards PyGithub returning a non-bool sentinel when a key is absent from the payload.
            if bool(permissions.admin) or bool(permissions.maintain) or bool(permissions.push):
                level = RepoAccessLevel.WRITE
            elif bool(permissions.triage) or bool(permissions.pull):
                level = RepoAccessLevel.READ
            else:
                continue
            members.append(RepoMember(uid=str(collaborator.id), username=collaborator.login, access_level=level))
        return self._dedupe_members(members)

    def is_branch_protected(self, repo_id: str, branch: str) -> bool:
        """
        Resolve protection via ``GET /repos/{owner}/{repo}/branches/{branch}``; the
        ``protected`` flag reflects both classic branch protection and ruleset-based
        rules. Fails closed on any error from the GitHub call — SDK exceptions and
        transport-layer failures (TLS, DNS, connection reset) alike, and a missing
        branch: a push DAIV can't confirm is allowed doesn't happen.
        """
        repo = self.client.get_repo(repo_id, lazy=True)
        try:
            return bool(repo.get_branch(branch).protected)
        except Exception:  # noqa: BLE001 — fail closed on SDK + transport errors per docstring
            logger.warning("Failed to check protection for %s@%s; assuming protected", repo_id, branch, exc_info=True)
            return True

    def list_branches(self, repo_id: str, search: str | None = None, limit: int = 20) -> list[str]:
        """
        Return up to ``limit`` branch names. GitHub's branches endpoint has no server-side
        search, so we filter client-side; PyGithub paginates lazily so we don't fetch more
        pages than needed when ``limit`` is reached.
        """
        repo = self.client.get_repo(repo_id, lazy=True)
        needle = search.lower() if search else None
        names: list[str] = []
        for branch in repo.get_branches():
            if needle is not None and needle not in branch.name.lower():
                continue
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
            The content of the file, or None when no file is at the path (nothing, a directory or a submodule).

        Raises:
            UnicodeDecodeError: The file isn't UTF-8 text.
        """
        repo = self.client.get_repo(repo_id, lazy=True)
        try:
            content = repo.get_contents(file_path, ref=ref)
        except GithubException as e:
            error_message = str(getattr(e, "data", {}).get("message", "")).lower()
            if e.status == 404 and ("repository is empty" in error_message or "not found" in error_message):
                return None
            raise
        if isinstance(content, list) or content.type != "file":
            return None
        return content.decoded_content.decode()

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
        """
        events = [
            "push",
            "issues",
            "pull_request_review",
            "pull_request_review_comment",
            "issue_comment",
            "pull_request",
            "workflow_run",
        ]
        config = {
            "url": url,
            "content_type": "json",
            "secret": secret_token,
            "insecure_ssl": not enable_ssl_verification,
        }
        repo = self.client.get_repo(repo_id, lazy=True)

        for hook in repo.get_hooks():
            if hook.url == url:
                if not update:
                    return WebhookSetupResult.SKIPPED
                hook.edit("web", config, events, active=True)
                return WebhookSetupResult.UPDATED

        repo.create_hook("web", config, events, active=True)  # ty: ignore[invalid-argument-type]
        return WebhookSetupResult.CREATED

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
            # The token rides a command-scoped env header, not the clone URL, so it stays out of argv and of the
            # .git/config seeded into the sandbox. LFS content stays as pointers: RepoCheckout fetches it.
            clone_dir = Path(tmpdir) / "repo"
            clone_dir.mkdir(exist_ok=True)

            def clone_with(auth_env: GitAuthEnv | None) -> Repo:
                return Repo.clone_from(
                    repository.clone_url,
                    clone_dir,
                    branch=sha,
                    env={**(auth_env.as_env() if auth_env else {}), "GIT_LFS_SKIP_SMUDGE": "1"},
                )

            try:
                repo = self.with_git_auth(repository, clone_with)
            except GitCommandError as e:
                if is_git_ref_not_found_text(f"{e.stderr or ''} {e}"):
                    raise CloneRefNotFoundError(sha, repository.slug) from e
                raise
            self._configure_commit_identity(repo)
            yield repo

    def probe_branch(self, repository: Repository, branch: str) -> bool:
        """
        Ask the API for ``branch``. An installation token git accepts as soon as it is minted needs no warming, so
        unlike GitLab's probe this one leaves the credential alone. A failed call reads as ``False``: the caller
        clones, which reports the real error. So does a renamed branch, which the API follows to its new name but
        ``git clone --branch`` does not.
        """
        try:
            found = self.client.get_repo(repository.slug, lazy=True).get_branch(branch)
        except Exception as exc:  # noqa: BLE001 — the clone it falls back to reports the real error
            if not is_not_found(exc):
                logger.warning(
                    "Could not probe %s for branch %r; cloning instead", repository.slug, branch, exc_info=True
                )
            return False
        return found.name == branch

    def _mint_installation_token(self, repository: Repository) -> str:
        """Mint a short-lived installation token scoped to this repository only.

        An unscoped installation token is valid for *every* repository the installation covers, so
        both the clone credential and the egress-proxy secret would carry cross-repo write access.
        PyGithub's ``get_access_token`` cannot restrict the token (no ``repository_ids`` support),
        so the same REST endpoint is called directly through the integration's app-authenticated
        requester, mirroring ``get_access_token``'s headers.

        It carries ``contents: write``, plus ``workflows: write`` when the installation grants it, since
        GitHub refuses a push that changes ``.github/workflows/`` without it. The grant is read fresh on
        each mint: requesting a permission the installation no longer has fails the mint, and this client
        lives as long as the process."""
        permissions = {"contents": "write"}
        installation = self._integration.get_app_installation(self.client_installation.id)
        if installation.permissions.get("workflows") == "write":
            permissions["workflows"] = "write"
        _headers, response = self._integration.requester.requestJsonAndCheck(
            "POST",
            f"/app/installations/{self.client_installation.id}/access_tokens",
            headers={"Accept": Consts.mediaTypeIntegrationPreview},
            input={"permissions": permissions, "repository_ids": [repository.pk]},
        )
        # requestJsonAndCheck raises GithubException on non-2xx, but a 2xx whose body lacks "token"
        # (API contract drift) would otherwise surface as a bare, contextless KeyError far downstream.
        if "token" not in response:
            raise RuntimeError(
                f"GitHub installation-token response for installation {self.client_installation.id} "
                f"contained no 'token' (keys: {sorted(response)})"
            )
        return response["token"]

    def with_git_auth(
        self, repository: Repository, operation: Callable[[GitAuthEnv | None], T], *, scoped_only: bool = False
    ) -> T:
        """Run ``operation`` with an installation token minted now for ``repository`` alone (see
        :meth:`_mint_installation_token`), so ``scoped_only`` holds either way."""
        return operation(GitAuthEnv.for_token(repository.clone_url, self._mint_installation_token(repository)))

    def _git_egress_token(self, repository: Repository, *, scoped_only: bool = False) -> str | None:
        """Mint the same repository-scoped installation token used to clone (see :meth:`_mint_installation_token`).

        The egress proxy injects this token over the ``Authorization`` header for *every* request to
        the platform host (the platform rule matches all methods and forces interception) — which is
        also why the token must be repository-scoped: anything running in the sandbox can send
        authenticated requests to that host. DAIV's publish push runs from inside the sandbox and
        goes through the same path, so the injected token must be **write**-capable or the push is
        rejected. When the installation grants ``workflows: write`` the token carries it too, so code in
        the sandbox can then change workflow files as well. The agent is still prevented from pushing
        ad-hoc from ``bash`` by the command policy, not by withholding write scope here."""
        return self._mint_installation_token(repository)

    # Issue
    def get_issue(self, repo_id: str, issue_id: int) -> Issue:
        """
        Get an issue.

        Args:
            repo_id: The repository ID.
            issue_id: The issue ID.

        Returns:
            The issue object.
        """
        repo = self.client.get_repo(repo_id, lazy=True)
        issue = repo.get_issue(issue_id)
        return Issue(
            id=issue.id,
            iid=issue.number,
            title=issue.title,
            description=issue.body,
            state=issue.state,
            assignee=User(id=issue.assignee.id, username=issue.assignee.login, name=issue.assignee.name)  # ty: ignore[deprecated]
            if issue.assignee  # ty: ignore[deprecated]
            else None,
            author=User(id=issue.user.id, username=issue.user.login, name=issue.user.name) if issue.user else None,  # ty: ignore[invalid-argument-type]
            labels=[label.name for label in issue.labels],
        )

    def create_issue(self, repo_id: str, title: str, description: str, labels: list[str] | None = None) -> int:
        """
        Create an issue in a repository.

        Args:
            repo_id: The repository ID.
            title: The issue title.
            description: The issue description.
            labels: Optional list of labels to apply to the issue.

        Returns:
            The created issue number.
        """
        repo = self.client.get_repo(repo_id, lazy=True)
        issue = repo.create_issue(title=title, body=description, labels=labels or [])
        return issue.number

    @staticmethod
    def _require_on(url: str, number: int, comment_id: int) -> None:
        """Raise ``UnknownObjectException`` unless ``url``, a comment's issue or pull request API URL, names
        ``number``: GitHub looks a comment up by its id across the whole repository."""
        if url.rstrip("/").rsplit("/", 1)[-1] != str(number):
            raise UnknownObjectException(404, {"message": f"Comment {comment_id} is not on #{number}"})

    def get_issue_note(self, repo_id: str, issue_id: int, note_id: int) -> Note:
        """
        Get a comment on an issue.

        Args:
            repo_id: The repository ID.
            issue_id: The issue number.
            note_id: The comment ID.

        Returns:
            The comment as a note.
        """
        issue = self.client.get_repo(repo_id, lazy=True).get_issue(issue_id)
        comment = issue.get_comment(note_id)
        self._require_on(comment.issue_url, issue_id, note_id)
        return self._serialize_comment(comment, NoteableType.ISSUE)

    def get_issue_labeler(self, repo_id: str, issue_id: int, labels: Collection[str]) -> User | None:
        """
        The account that last added one of ``labels`` to the issue, from its events.

        Args:
            repo_id: The repository ID.
            issue_id: The issue number.
            labels: The label names, matched ignoring case.

        Returns:
            The account, or ``None`` when no one added any of them.
        """
        issue = self.client.get_repo(repo_id, lazy=True).get_issue(issue_id)
        last = next(
            (
                event
                for event in issue.get_events().reversed
                if event.event == "labeled"
                and event.label
                and has_bot_label([event.label.name], labels)
                and event.actor
            ),
            None,
        )
        return None if last is None else User(id=last.actor.id, username=last.actor.login)

    def create_issue_comment(
        self, repo_id: str, issue_id: int, body: str, reply_to_id: str | None = None
    ) -> str | None:
        """
        Comment on an issue.

        Args:
            repo_id: The repository ID.
            issue_id: The issue ID.
            body: The comment body.
            reply_to_id: The ID of the comment to reply to. This is not supported for GitHub.

        Returns:
            The comment ID.
        """
        return self.client.get_repo(repo_id, lazy=True).get_issue(issue_id).create_comment(body).id  # ty: ignore[invalid-explicit-return]

    def create_issue_emoji(self, repo_id: str, issue_id: int, emoji: Emoji, note_id: int | None = None):
        """
        Create an emoji in a note of an issue.
        """
        if not (emoji_reaction := EMOJI_MAP.get(emoji)):
            raise ValueError(f"Unsupported emoji: {emoji}")

        issue = self.client.get_repo(repo_id, lazy=True).get_issue(issue_id)
        if note_id is not None:
            issue.get_comment(note_id).create_reaction(emoji_reaction)
        else:
            issue.create_reaction(emoji_reaction)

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
        if not (emoji_reaction := EMOJI_MAP.get(emoji)):
            raise ValueError(f"Unsupported emoji: {emoji}")

        issue = self.client.get_repo(repo_id, lazy=True).get_issue(issue_id)
        current_user_id = self.current_user.id

        for reaction in issue.get_reactions():
            if reaction.content == emoji_reaction and reaction.user.id == current_user_id:
                return True

        return False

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
        Create a merge request or update an existing one if it already exists based on the source and target branches.

        Args:
            repo_id: The repository ID.
            source_branch: The source branch.
            target_branch: The target branch.
            title: The title.
            description: The description.
            labels: The labels.
            assignee_id: The assignee ID.
            as_draft: Whether to create the merge request as a draft.

        Returns:
            The merge request data.
        """
        repo = self.client.get_repo(repo_id, lazy=True)

        try:
            pr = repo.create_pull(base=target_branch, head=source_branch, title=title, body=description, draft=as_draft)
        except GithubException as e:
            if e.status != 422 or not any(
                error.get("message").startswith("A pull request already exists for")
                for error in e.data.get("errors", [])
            ):
                raise e

            prs = repo.get_pulls(base=target_branch, head=source_branch, state="open")

            if not prs:
                raise e

            pr = prs[0]
            pr.edit(title=title, body=description)

            if pr.draft and not as_draft:
                pr.mark_ready_for_review()
            elif not pr.draft and as_draft:
                pr.convert_to_draft()

        if labels is not None and not any(label.name in labels for label in pr.labels):
            pr.add_to_labels(*labels)

        if assignee_id and not any(assignee.login == assignee_id for assignee in pr.assignees):
            pr.add_to_assignees(assignee_id)  # ty: ignore[invalid-argument-type]

        return self._serialize_pull_request(repo_id, pr)

    def get_merge_request_by_branches(self, repo_id: str, source_branch: str) -> MergeRequest | None:
        """
        Return the open pull request whose head branch is ``source_branch`` (any base), or ``None``.

        A head branch can feed several open PRs (to different bases); ``sort``/``direction`` pin the
        pick to the oldest so the choice is deterministic rather than API-default ordering.

        Args:
            repo_id: The repository ID.
            source_branch: The head branch.

        Returns:
            The oldest open PR with this head branch, otherwise ``None``.
        """
        repo = self.client.get_repo(repo_id, lazy=True)
        owner = repo_id.split("/", 1)[0]
        prs = repo.get_pulls(state="open", head=f"{owner}:{source_branch}", sort="created", direction="asc")
        # GitHub's `head` filter (owner:ref) is only advisory; re-check head.ref client-side so a
        # loosely-matched filter can't return a PR on a different branch name. Pull lazily (like
        # GitLab): take the first match, then peek one more only to detect duplicates.
        matches = (p for p in prs if p.head.ref == source_branch and not self._is_from_fork(p))
        pr = next(matches, None)
        if pr is None:
            return None
        if next(matches, None) is not None:
            logger.warning(
                "Multiple open PRs for head %s in %s; using the oldest (#%s).", source_branch, repo_id, pr.number
            )
        return self._serialize_pull_request(repo_id, pr)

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
        repo = self.client.get_repo(repo_id, lazy=True)
        pr = repo.get_pull(merge_request_id)

        if as_draft is not None and pr.draft and not as_draft:
            pr.mark_ready_for_review()
        elif as_draft is not None and not pr.draft and as_draft:
            pr.convert_to_draft()

        edit_fields = {}
        if title is not None:
            edit_fields["title"] = title

        if description is not None:
            edit_fields["body"] = description

        if edit_fields:
            pr.edit(**edit_fields)  # ty: ignore[invalid-argument-type]

        if labels is not None and not any(label.name in labels for label in pr.labels):
            pr.add_to_labels(*labels)

        if assignee_id is not None and not any(assignee.login == assignee_id for assignee in pr.assignees):
            pr.add_to_assignees(assignee_id)  # ty: ignore[invalid-argument-type]

        return self._serialize_pull_request(repo_id, pr)

    def create_merge_request_comment(
        self, repo_id: str, merge_request_id: int, body: str, reply_to: CommentThread | None = None
    ) -> str | None:
        """
        Comment on a merge request.

        Args:
            repo_id: The repository ID.
            merge_request_id: The merge request ID.
            body: The comment body.
            reply_to: The thread to reply in; only a diff thread takes replies, so any other gets a new comment.

        Returns:
            The ID of the comment.
        """
        pr = self.client.get_repo(repo_id, lazy=True).get_pull(merge_request_id)
        if reply_to and reply_to.on_diff:
            return pr.create_review_comment_reply(int(reply_to.id), body).id  # ty: ignore[invalid-explicit-return]
        return pr.create_issue_comment(body).id  # ty: ignore[invalid-explicit-return]

    def _workflow_run_to_pipeline(self, run, *, with_jobs: bool = True) -> Pipeline:
        jobs = run.jobs() if with_jobs else []
        return Pipeline(
            id=run.id,
            iid=None,
            sha=run.head_sha,
            status=github_conclusion_to_status(run.conclusion),
            web_url=run.html_url,
            workflow_id=run.workflow_id,
            workflow_name=run.name or "",
            jobs=[
                Job(
                    id=job.id,
                    name=job.name,
                    status=github_conclusion_to_status(job.conclusion),  # ty: ignore[invalid-argument-type]
                    stage="",
                    # The Actions API does not expose per-job required-ness, so a
                    # continue-on-error job's failure counts as real.
                    allow_failure=False,
                    failure_reason=None,
                )
                for job in jobs
            ],
        )

    def get_pipeline(self, repo_id: str, pipeline_id: int) -> Pipeline | None:
        repo = self.client.get_repo(repo_id, lazy=True)
        try:
            return self._workflow_run_to_pipeline(repo.get_workflow_run(pipeline_id))
        except GithubException as exc:
            # 404 only: a 403 is a rate limit or a revoked token, and answering None there makes an
            # outage read as "no pipeline yet" — which the watch waits out in silence.
            if exc.status == 404:
                return None
            raise

    def get_latest_pipeline_for_ref(self, repo_id: str, ref: str) -> Pipeline | None:
        repo = self.client.get_repo(repo_id, lazy=True)
        # ``totalCount`` costs its own request without populating the list, so take the first
        # item straight off the iterator instead of counting and then indexing.
        run = next(iter(repo.get_workflow_runs(branch=ref)), None)  # ty: ignore[invalid-argument-type]
        return self._workflow_run_to_pipeline(run) if run is not None else None

    def get_latest_pipelines_for_ref(self, repo_id: str, ref: str) -> list[Pipeline]:
        """The newest run of each workflow on the head commit of ``ref``, without its jobs; empty when the branch is
        gone."""
        repo = self.client.get_repo(repo_id, lazy=True)
        try:
            head_sha = repo.get_branch(ref).commit.sha
        except GithubException as exc:
            if exc.status == 404:
                return []
            raise
        newest: dict[int, WorkflowRun] = {}
        for run in repo.get_workflow_runs(branch=ref, head_sha=head_sha):  # ty: ignore[invalid-argument-type]
            newest.setdefault(run.workflow_id, run)
        return [self._workflow_run_to_pipeline(run, with_jobs=False) for run in newest.values()]

    def get_merge_request_diff_stats(self, repo_id: str, merge_request_id: int) -> MergeRequestDiffStats:
        """
        Get diff statistics for a pull request.

        Args:
            repo_id: The repository ID.
            merge_request_id: The pull request number.

        Returns:
            The diff statistics (lines added, lines removed, files changed).
        """
        repo = self.client.get_repo(repo_id, lazy=True)
        pr = repo.get_pull(merge_request_id)
        return MergeRequestDiffStats(
            lines_added=pr.additions, lines_removed=pr.deletions, files_changed=pr.changed_files
        )

    def get_merge_request_commits(self, repo_id: str, merge_request_id: int) -> list[MergeRequestCommit]:
        """
        Get the pre-squash commit list for a pull request, one paginated listing; GitHub limits
        PR commits to 250, so no explicit cap is applied.

        Args:
            repo_id: The repository ID.
            merge_request_id: The pull request number.

        Returns:
            List of commits with their sha and author email.
        """
        pr = self.client.get_repo(repo_id, lazy=True).get_pull(merge_request_id)
        result: list[MergeRequestCommit] = []
        for commit in pr.get_commits():
            author = commit.commit.author if commit.commit else None
            result.append(MergeRequestCommit(sha=commit.sha, author_email=(author.email if author else "") or ""))
        return result

    def get_commit_line_stats(self, repo_id: str, sha: str) -> tuple[int, int]:
        """
        Get a commit's line stats, one API call.

        Args:
            repo_id: The repository ID.
            sha: The commit sha.

        Returns:
            The lines added and removed; ``(0, 0)`` when GitHub fails to return them.
        """
        try:
            stats = self.client.get_repo(repo_id, lazy=True).get_commit(sha).stats
        except GithubException:
            logger.warning("Failed to fetch stats for commit %s in %s, counting zero lines", sha, repo_id)
            return 0, 0
        return (stats.additions, stats.deletions) if stats else (0, 0)

    def get_bot_commit_email(self) -> str:
        """
        Return the email address DAIV uses when authoring commits on GitHub.
        """
        bot_login = self._bot_login
        bot_user_id = self.current_user.id
        return f"{bot_user_id}+{bot_login}@users.noreply.github.com"

    def get_merged_commit(self, repo_id: str, merge_request_id: int) -> str | None:
        """``merge_commit_sha``: the merge, squash or last rebased commit once merged."""
        pull = self.client.get_repo(repo_id, lazy=True).get_pull(merge_request_id)
        return pull.merge_commit_sha if pull.merged else None

    def is_ancestor(self, repo_id: str, ancestor: str, descendant: str) -> bool:
        comparison = self.client.get_repo(repo_id, lazy=True).compare(ancestor, descendant)
        return comparison.status in ("ahead", "identical")

    def get_merge_request(self, repo_id: str, merge_request_id: int) -> MergeRequest:
        """
        Get a pull request.

        Args:
            repo_id: The repository ID.
            merge_request_id: The merge request ID.

        Returns:
            The pull request.
        """
        repo = self.client.get_repo(repo_id, lazy=True)
        mr = repo.get_pull(merge_request_id)
        return self._serialize_pull_request(
            repo_id, mr, merged=mr.merged, closed=mr.state == "closed" and not mr.merged
        )

    def set_review_check(
        self, repo_id: str, merge_request_id: int, check: ReviewCheck, *, platform_id: int | None
    ) -> int | None:
        """A check run named ``REVIEW_CHECK_NAME``: created on ``check.sha``, or edited by its id. No state is a
        ``failure``, so a required check never blocks the merge. A 403 is a missing **Checks** permission."""
        repo = self.client.get_repo(repo_id, lazy=True)
        fields = _CHECK_RUN_FIELDS[check.state] | {"output": {"title": check.description, "summary": check.description}}
        if check.details_url:
            fields["details_url"] = check.details_url
        try:
            if platform_id is None:
                return repo.create_check_run(name=REVIEW_CHECK_NAME, head_sha=check.sha, **fields).id  # ty: ignore[invalid-argument-type]
            repo.get_check_run(platform_id).edit(**fields)  # ty: ignore[invalid-argument-type]
        except GithubException as err:
            if err.status == 403:
                raise ReviewCheckRefused(f"GitHub refused the review check on {repo_id}") from err
            raise
        return platform_id

    def get_merge_request_note(
        self, repo_id: str, merge_request_id: int, note_id: int, *, on_diff: bool = False
    ) -> Note:
        """
        Get a comment on the pull request conversation, or with ``on_diff`` a review comment on its diff.

        Args:
            repo_id: The repository ID.
            merge_request_id: The pull request number.
            note_id: The comment ID.
            on_diff: Whether the comment is a review comment.

        Returns:
            The comment as a note.
        """
        if on_diff:
            pr = self.client.get_repo(repo_id, lazy=True).get_pull(merge_request_id)
            review_comment = pr.get_review_comment(note_id)
            self._require_on(review_comment.pull_request_url, merge_request_id, note_id)
            return self._serialize_comment(review_comment, NoteableType.MERGE_REQUEST, note_type=NoteType.DIFF_NOTE)
        # A comment on the pull request conversation is an issue comment. Going through the issue
        # keeps this to one request: reaching it via ``get_pull`` would fetch the whole PR first.
        issue = self.client.get_repo(repo_id, lazy=True).get_issue(merge_request_id)
        comment = issue.get_comment(note_id)
        self._require_on(comment.issue_url, merge_request_id, note_id)
        return self._serialize_comment(comment, NoteableType.MERGE_REQUEST)

    def create_merge_request_note_emoji(
        self, repo_id: str, merge_request_id: int, emoji: Emoji, note_id: int, *, on_diff: bool = False
    ):
        """
        React to a comment on the pull request.

        A conversation comment is an issue comment, so it resolves on the issues API; a review (diff) comment resolves
        on the pull requests API only.
        """
        if not on_diff:
            self.create_issue_emoji(repo_id, issue_id=merge_request_id, emoji=emoji, note_id=note_id)
            return
        if not (emoji_reaction := EMOJI_MAP.get(emoji)):
            raise ValueError(f"Unsupported emoji: {emoji}")
        pr = self.client.get_repo(repo_id, lazy=True).get_pull(merge_request_id)
        pr.get_review_comment(note_id).create_reaction(emoji_reaction)

    # Merge history
    def bot_commit_names(self) -> frozenset[str]:
        return frozenset({self._bot_login})

    def get_platform_account(self, uid: str) -> HistoryAccount | None:
        try:
            _headers, user = self.client.requester.requestJsonAndCheck("GET", f"/user/{uid}")
        except GithubException as err:
            if is_refused(err):
                return None
            raise
        return HistoryAccount(
            uid=uid,
            username=user["login"],
            name=user.get("name") or "",
            email=user.get("email") or "",
            is_bot=user.get("type") == "Bot",
        )

    def iter_merge_request_history(
        self, repo_id: str, *, updated_since: datetime, resume: str = ""
    ) -> Iterator[HistoryPage]:
        """Newest update first, so the history is complete only once the walk ends, and only up to when it began."""
        walk: dict[str, Any] = (
            json.loads(resume)
            if resume
            else {"cursor": None, "since": updated_since.isoformat(), "began": datetime.now(UTC).isoformat()}
        )
        since, began = datetime.fromisoformat(walk["since"]), datetime.fromisoformat(walk["began"])
        while True:
            repository = self._graphql(_HISTORY_QUERY, repo_id, size=HISTORY_PAGE_SIZE, cursor=walk["cursor"])
            listed = repository["pullRequests"]
            items = [self._to_history_item(node) for node in listed["nodes"]]
            fresh = [item for item in items if item.updated_at >= since]
            if len(fresh) < len(items) or not listed["pageInfo"]["hasNextPage"]:
                yield HistoryPage(items=fresh, updated_through=began, as_of=began)
                return
            walk = walk | {"cursor": listed["pageInfo"]["endCursor"]}
            yield HistoryPage(items=fresh, resume=json.dumps(walk))

    def iter_bot_merge_requests(self, *, opened_since: datetime | None = None) -> Iterator[list[tuple[str, datetime]]]:
        """Search stops at 1,000 results, so each page starts again from the last opening time seen; when a whole page
        has one opening time, the following pages of the same query are read first."""
        installation = self.client_installation
        search = f"is:pr author:app/{installation.app_slug} user:{installation.account.login}"
        since, page = opened_since, 1
        while True:
            _headers, answer = self.client.requester.requestJsonAndCheck(
                "GET",
                "/search/issues",
                parameters={
                    "q": f"{search} created:>={since.strftime('%Y-%m-%dT%H:%M:%SZ')}" if since else search,
                    "sort": "created",
                    "order": "asc",
                    "per_page": SEARCH_PAGE_SIZE,
                    "page": page,
                },
            )
            listed = [
                (row["repository_url"].partition("/repos/")[2], datetime.fromisoformat(row["created_at"]))
                for row in answer["items"]
            ]
            yield listed
            if not listed or (page - 1) * SEARCH_PAGE_SIZE + len(listed) >= answer["total_count"]:
                return
            last = listed[-1][1]
            since, page = (last, 1) if since is None or last > since else (since, page + 1)

    def get_merge_request_authorship(self, repo_id: str, merge_request_id: int, *, deadline: Deadline) -> Authorship:
        commits: list[HistoryCommit] = []
        cursor = None
        while True:
            deadline.check()
            repository = self._graphql(_COMMITS_QUERY, repo_id, number=merge_request_id, cursor=cursor)
            listed = repository["pullRequest"]["commits"]
            commits += self._to_history_commits(listed)
            if not listed["pageInfo"]["hasNextPage"]:
                return Authorship.of(commits, self.bot_identity)
            cursor = listed["pageInfo"]["endCursor"]

    def _graphql(self, query: str, repo_id: str, **variables: Any) -> dict[str, Any]:
        """The ``repository`` a GraphQL query answers with.

        Raises:
            PlatformRateLimitedError: the limit is reached, or the last answer left too few points for runs.
        """
        if self._graphql_points is not None and self._graphql_points < GRAPHQL_POINTS_KEPT:
            raise PlatformRateLimitedError(f"{self._graphql_points} GraphQL points are left, which are for runs")
        owner, _, name = repo_id.partition("/")
        try:
            _headers, answer = self.client.requester.graphql_query(query, {"owner": owner, "name": name, **variables})
        except GithubException as err:
            errors = err.data.get("errors") if isinstance(err.data, dict) else None
            if any(error.get("type") in ("RATE_LIMITED", "RATE_LIMIT") for error in errors or []):
                raise PlatformRateLimitedError("GitHub's GraphQL rate limit is reached") from err
            raise
        # ``rateLimit`` is null on a GitHub Enterprise Server without rate limits, its default.
        self._graphql_points = (answer["data"]["rateLimit"] or {}).get("remaining")
        return answer["data"]["repository"]

    def _to_history_item(self, node: dict[str, Any]) -> HistoryItem:
        state = HistoryState(node["state"].lower())
        assignees = [self._to_history_account(user) for user in node["assignees"]["nodes"]]
        commits = node["commits"]
        return HistoryItem(
            iid=node["number"],
            title=node["title"],
            state=state,
            author=self._to_history_account(node["author"]),
            assignee=next((account for account in assignees if account and account.uid != self.bot_identity.uid), None),
            source_branch=node["headRefName"],
            target_branch=node["baseRefName"],
            head_sha=node["headRefOid"] or "",
            merge_commit_sha=node["mergeCommit"]["oid"] if state == HistoryState.MERGED and node["mergeCommit"] else "",
            opened_at=node["createdAt"],
            merged_at=node["mergedAt"],
            closed_at=node["closedAt"],
            updated_at=node["updatedAt"],
            authorship=None
            if commits["pageInfo"]["hasNextPage"]
            else Authorship.of(self._to_history_commits(commits), self.bot_identity),
        )

    def _to_history_commits(self, listed: dict[str, Any]) -> list[HistoryCommit]:
        return [
            HistoryCommit(
                sha=commit["oid"],
                name=(commit["author"] or {}).get("name") or "",
                email=(commit["author"] or {}).get("email") or "",
                authored_at=commit["authoredDate"],
                is_merge=commit["parents"]["totalCount"] > 1,
                account=self._to_history_account((commit["author"] or {}).get("user")),
            )
            for commit in (node["commit"] for node in listed["nodes"])
        ]

    @staticmethod
    def _to_history_account(user: dict[str, Any] | None) -> HistoryAccount | None:
        """``None`` for a deleted account. A bot's login ends in ``[bot]`` everywhere but in a ``Bot`` node; without a
        ``__typename``, any other login leaves ``is_bot`` unknown."""
        if not user or not user.get("databaseId"):
            return None
        if user.get("__typename") == "Bot" or user["login"].endswith("[bot]"):
            is_bot = True
        else:
            is_bot = False if "__typename" in user else None
        username = f"{user['login'].removesuffix('[bot]')}[bot]" if is_bot else user["login"]
        name = user.get("name") or ""
        return HistoryAccount(uid=str(user["databaseId"]), username=username, name=name, is_bot=is_bot)

    # User
    @cached_property
    def current_user(self) -> User:
        """
        Get the current user.
        """
        # GitHub name the bot with the app slug and [bot] suffix.
        # Maybe there's a better way to get the bot user, but this is the only way I found so far.

        user = self.client.get_user(self._bot_login)
        return User(id=user.id, username=self.client_installation.app_slug, name=user.name)

    def _serialize_comment(
        self,
        comment: IssueComment | PullRequestComment,
        noteable_type: NoteableType,
        *,
        note_type: NoteType = NoteType.DISCUSSION_NOTE,
    ) -> Note:
        """
        Serialize an issue comment, which is also what a pull request conversation comment is, or a review comment on
        the diff, ``note_type`` ``DIFF_NOTE``.

        The author's ``name`` is left out: nothing reads it, and PyGithub completes a missing one with a ``/users``
        request per comment.
        """
        return Note(
            id=comment.id,
            body=comment.body,
            type=note_type,
            noteable_type=noteable_type,
            system=False,
            resolvable=False,
            resolved=False,
            author=User(id=comment.user.id, username=comment.user.login),
        )

    def _serialize_pull_request(
        self, repo_id: str, pr: PullRequest, *, merged: bool = False, closed: bool = False
    ) -> MergeRequest:
        return MergeRequest(
            repo_id=repo_id,
            merge_request_id=pr.number,
            source_branch=pr.head.ref,
            target_branch=pr.base.ref,
            title=pr.title,
            description=pr.body or "",
            labels=[label.name for label in pr.labels],
            web_url=pr.html_url,
            sha=pr.head.sha,
            author=User(id=pr.user.id, username=pr.user.login, name=pr.user.name),
            draft=pr.draft,
            merged=merged,
            closed=closed,
            from_fork=self._is_from_fork(pr),
        )

    @staticmethod
    def _is_from_fork(pr: PullRequest) -> bool:
        """A deleted head repository (``head.repo`` null) counts: it can't be this repository."""
        head_repo = pr.head.repo
        return head_repo is None or head_repo.id != pr.base.repo.id
