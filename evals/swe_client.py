from __future__ import annotations

import logging
import shutil
import tempfile
from contextlib import contextmanager
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from git import Repo

from codebase.base import (
    GitPlatform,
    Issue,
    MergeRequest,
    MergeRequestCommit,
    MergeRequestDiffStats,
    Note,
    RepoMember,
    Repository,
    User,
)
from codebase.clients import RepoClient
from codebase.clients.utils import safe_slug

if TYPE_CHECKING:
    from collections.abc import Collection, Generator, Iterator
    from datetime import datetime

    from codebase.base import Authorship, Deadline, HistoryAccount, HistoryPage, ReviewCheck
    from codebase.clients.base import CommentThread, Emoji, WebhookSetupResult

logger = logging.getLogger("daiv.clients")


class SWERepoClient(RepoClient):
    """
    SWE-bench client to interact with public OSS repositories without credentials.

    This client is designed for SWE-bench style evaluations where repositories
    are cloned temporarily and cleaned up after use. It does not support
    issue/MR/CI operations as those are not needed for SWE-bench evaluations.

    ``evals/swebench.py`` hands each run a fresh instance through ``set_runtime_ctx(repo_client=...)``, since the
    loaded clone is per-instance state.
    """

    client: None = None  # No API client needed
    git_platform = GitPlatform.SWE

    def __init__(self, repo_host: str):
        """
        Initialize the SWE client.

        Args:
            repo_host: The repository host to clone from, e.g. ``github.com``.
        """
        self.repo_host = repo_host
        self._loaded_repo: Repo | None = None

    def get_repository(self, repo_id: str) -> Repository:
        """
        Get a repository object for a public OSS repository.

        Args:
            repo_id: The repository identifier in format "owner/name" (e.g., "psf/requests").

        Returns:
            The repository object.
        """
        if "/" not in repo_id:
            raise ValueError(f"Invalid repo_id format: {repo_id}. Expected format: 'owner/name'")

        owner, name = repo_id.split("/", 1)
        clone_url = f"https://{self.repo_host}/{repo_id}.git"
        html_url = f"https://{self.repo_host}/{repo_id}"

        return Repository(
            pk=hash(repo_id) % (2**31),  # Generate a deterministic pseudo-ID
            slug=repo_id,
            name=name,
            clone_url=clone_url,
            html_url=html_url,
            default_branch="main",  # Default assumption, can be overridden
            git_platform=self.git_platform,
            topics=[],
        )

    def list_repositories(
        self, search: str | None = None, topics: list[str] | None = None, limit: int | None = None
    ) -> list[Repository]:
        """
        List repositories is not supported for SWE client.

        Raises:
            NotImplementedError: This operation is not supported.
        """
        raise NotImplementedError("SWERepoClient does not support listing repositories")

    def get_repository_languages(self, repo_id: str) -> dict[str, float]:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support repository languages")

    def list_repository_members(self, repo_id: str) -> list[RepoMember]:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support listing repository members")

    def is_branch_protected(self, repo_id: str, branch: str) -> bool:
        """SWE sandbox repos have no remote branch protection."""
        return False

    def list_branches(self, repo_id: str, search: str | None = None, limit: int = 20) -> list[str]:
        """List branches is not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support listing branches")

    def get_repository_file(self, repo_id: str, file_path: str, ref: str) -> str | None:
        """
        Get the content of a file in a repository.

        Requires load_repo to have been called first.

        Args:
            repo_id: The repository identifier.
            file_path: The file path.
            ref: The branch, tag, or commit SHA.

        Returns:
            The content of the file, or None if the file doesn't exist.

        Raises:
            RuntimeError: If load_repo has not been called.
            UnicodeDecodeError: If the file isn't UTF-8 text.
        """
        if self._loaded_repo is None:
            raise RuntimeError(
                "Repository not loaded. Call load_repo() before using get_repository_file(). "
                "This method requires a repository to be loaded via the load_repo context manager."
            )

        file_path_obj = Path(self._loaded_repo.working_dir) / file_path
        if not file_path_obj.exists():
            return None

        return file_path_obj.read_text(encoding="utf-8")

    def set_repository_webhooks(
        self,
        repo_id: str,
        url: str,
        push_events_branch_filter: str | None = None,
        enable_ssl_verification: bool = True,
        secret_token: str | None = None,
        update: bool = False,
    ) -> WebhookSetupResult:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support webhooks")

    @contextmanager
    def load_repo(self, repository: Repository, sha: str) -> Generator[Repo]:
        """
        Clone a repository to a temporary directory and checkout the specified commit.

        Sets _loaded_repo that other methods can use to access the repository.

        Args:
            repository: The repository object.
            sha: The commit SHA or branch name to checkout.

        Yields:
            The repository object cloned to the temporary directory.
        """
        with tempfile.TemporaryDirectory(prefix=f"{safe_slug(repository.slug)}-{repository.pk}") as tmpdir:
            logger.debug("Cloning repository %s to %s", repository.clone_url, tmpdir)

            clone_dir = Path(tmpdir) / "repo"
            clone_dir.mkdir(parents=True, exist_ok=True)
            # Clone the repository without depth restriction to ensure the specific commit is available
            # For SWE-bench, we often need specific historical commits, so a full clone is necessary
            repo = Repo.clone_from(repository.clone_url, clone_dir)
            # Detach so the base commit is never tied to a branch ref — branch refs are
            # removed by the sanitization below.
            repo.git.checkout("--detach", sha)
            self._sanitize_history(repo)

            # Store instance variable for reuse by other methods
            self._loaded_repo = repo

            try:
                yield repo
            finally:
                # Clear instance variable when context exits
                self._loaded_repo = None

    @staticmethod
    def _sanitize_history(repo: Repo) -> None:
        """
        Drop every ref that could reveal commits made after the checked-out base commit.

        SWE-bench style evals check out a historical base commit of a full clone; the
        upstream fix for the very issue under evaluation is often already merged upstream,
        so remote refs, local branches, tags and reflogs would let the agent read the
        answer via ``git log --all`` / ``git show`` (observed in real eval runs). Tags
        pointing at ancestors of the base commit are kept — VCS-versioning tools
        (setuptools-scm, hatch-vcs) need them for editable installs.

        Unreachable objects stay in the pack (``git gc --prune`` is prohibitively slow on
        large repos), but without refs or reflogs they are not discoverable.
        """
        head_commit = repo.head.commit
        for branch in list(repo.branches):
            repo.delete_head(branch, force=True)
        for remote in list(repo.remotes):
            repo.delete_remote(remote)
        for tag in list(repo.tags):
            if not repo.is_ancestor(tag.commit, head_commit):
                repo.delete_tag(tag)
        shutil.rmtree(Path(repo.git_dir) / "logs", ignore_errors=True)

    def get_issue(self, repo_id: str, issue_id: int) -> Issue:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support issues")

    def create_issue(self, repo_id: str, title: str, description: str, labels: list[str] | None = None) -> int:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support issue creation")

    def get_issue_note(self, repo_id: str, issue_id: int, note_id: int) -> Note:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support issue comments")

    def get_issue_labeler(self, repo_id: str, issue_id: int, labels: Collection[str]) -> User | None:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support issue events")

    def create_issue_comment(
        self, repo_id: str, issue_id: int, body: str, reply_to_id: str | None = None
    ) -> str | None:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support issue comments")

    def create_issue_emoji(self, repo_id: str, issue_id: int, emoji: Emoji, note_id: int | None = None):
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support issue emojis")

    def has_issue_reaction(self, repo_id: str, issue_id: int, emoji: Emoji) -> bool:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support issue reactions")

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
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support merge requests")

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
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support merge requests")

    def create_merge_request_comment(
        self, repo_id: str, merge_request_id: int, body: str, reply_to: CommentThread | None = None
    ) -> str | None:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support merge request comments")

    def get_merge_request_diff_stats(self, repo_id: str, merge_request_id: int) -> MergeRequestDiffStats:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support merge request diff stats")

    def get_merge_request_commits(self, repo_id: str, merge_request_id: int) -> list[MergeRequestCommit]:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support merge request commits")

    def get_commit_line_stats(self, repo_id: str, sha: str) -> tuple[int, int]:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support commit stats")

    def get_bot_commit_email(self) -> str:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support bot commit email")

    def get_merge_request(self, repo_id: str, merge_request_id: int) -> MergeRequest:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support merge requests")

    def get_merged_commit(self, repo_id: str, merge_request_id: int) -> str | None:
        """Not supported for SWE client: evals publish nothing."""
        raise NotImplementedError("SWERepoClient does not support merge requests")

    def is_ancestor(self, repo_id: str, ancestor: str, descendant: str) -> bool:
        """Not supported for SWE client: evals publish nothing."""
        raise NotImplementedError("SWERepoClient does not support commit ancestry")

    def get_merge_request_by_branches(self, repo_id: str, source_branch: str) -> MergeRequest | None:
        """SWE runs have no merge-request concept: there is never an open MR, so report
        none rather than raising — platform-agnostic callers (e.g. GitMiddleware's pre-run
        MR lookup) then fall through gracefully."""
        return None

    def get_merge_request_note(
        self, repo_id: str, merge_request_id: int, note_id: int, *, on_diff: bool = False
    ) -> Note:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support merge request comments")

    def create_merge_request_note_emoji(
        self, repo_id: str, merge_request_id: int, emoji: Emoji, note_id: int, *, on_diff: bool = False
    ):
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support merge request emojis")

    def set_review_check(
        self, repo_id: str, merge_request_id: int, check: ReviewCheck, *, platform_id: int | None
    ) -> int | None:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support review checks")

    def iter_merge_request_history(
        self, repo_id: str, *, updated_since: datetime, resume: str = ""
    ) -> Iterator[HistoryPage]:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support the merge history")

    def get_merge_request_authorship(self, repo_id: str, merge_request_id: int, *, deadline: Deadline) -> Authorship:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support the merge history")

    def bot_commit_names(self) -> frozenset[str]:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support the merge history")

    def iter_bot_merge_requests(self, *, opened_since: datetime | None = None) -> Iterator[list[tuple[str, datetime]]]:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support the merge history")

    def get_platform_account(self, uid: str) -> HistoryAccount | None:
        """Not supported for SWE client."""
        raise NotImplementedError("SWERepoClient does not support the merge history")

    @cached_property
    def current_user(self) -> User:
        """
        Get the current user. For SWE client, returns a dummy user.

        Returns:
            A dummy user object.
        """
        return User(id=0, username="swe-bench", name="SWE Bench")
