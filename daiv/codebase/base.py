from __future__ import annotations

import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime  # noqa: TC003 - required at runtime by Pydantic
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field

from codebase.exceptions import TurnOver

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

MAX_REPOS_PER_BATCH = 100


class GitPlatform(StrEnum):
    GITLAB = "gitlab"
    GITHUB = "github"
    SWE = "swe"
    """SWE-bench evals (``evals/swe_client.py``): public repositories, no platform API. Never ``CODEBASE_CLIENT``."""


def normalize_repo_id(value: str) -> str:
    """``value`` without surrounding whitespace and slashes: ``/group/project/`` is ``group/project``."""
    return value.strip().strip("/")


def _require_repo_id(value: str) -> str:
    if not (repo_id := normalize_repo_id(value)):
        raise ValueError("repo_id must name a repository.")
    return repo_id


RepoId = Annotated[str, AfterValidator(_require_repo_id)]
"""A repository path as a caller sends it, through :func:`normalize_repo_id`; a blank one is refused."""


class Scope(StrEnum):
    """
    Scope of the conversation.
    """

    GLOBAL = "Global"
    """The conversation is scoped to the global scope."""

    ISSUE = "Issue"
    """The conversation is scoped to an issue."""

    MERGE_REQUEST = "Merge Request"
    """The conversation is scoped to a merge request."""


class MergeRequestDiffStats(BaseModel):
    """Aggregated diff statistics for a merge request."""

    lines_added: int = Field(default=0, ge=0)
    lines_removed: int = Field(default=0, ge=0)
    files_changed: int = Field(default=0, ge=0)


class MergeRequestCommit(BaseModel):
    """Per-commit metadata from a merge request, used for author attribution."""

    sha: str = Field(min_length=1)
    author_email: str


class Repository(BaseModel):
    pk: int
    slug: str
    name: str
    clone_url: str
    html_url: str
    default_branch: str
    git_platform: GitPlatform
    topics: list[str] = Field(default_factory=list)
    activity_at: datetime | None = None


class Job(BaseModel):
    id: int
    name: str
    status: Literal[
        "canceled",
        "canceling",
        "created",
        "failed",
        "manual",
        "pending",
        "preparing",
        "running",
        "scheduled",
        "skipped",
        "success",
        "waiting_for_callback",
        "waiting_for_resource",
    ]
    stage: str
    allow_failure: bool
    failure_reason: str | None = None

    def is_failed(self) -> bool:
        return self.status == "failed"


class Pipeline(BaseModel):
    """A CI run on a commit. ``workflow_id`` and ``workflow_name`` name the GitHub Actions workflow it is a run of, one
    of several on a commit; a GitLab pipeline covers the whole commit and names none."""

    id: int
    iid: int | None = None
    sha: str
    status: str
    web_url: str
    jobs: list[Job] = Field(default_factory=list)
    workflow_id: int | None = None
    workflow_name: str = ""


class ReviewCheckState(StrEnum):
    """What DAIV's review check shows: no state fails a pipeline or a required check."""

    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    SUCCESS = "success"
    NEUTRAL = "neutral"


class ReviewCheck(BaseModel):
    """DAIV's review check on the commit ``sha``: a commit status on GitLab, a check run on GitHub."""

    sha: str
    state: ReviewCheckState
    description: str
    details_url: str | None = None


class TriggeredPipeline(BaseModel):
    """A pipeline the agent asked the platform to create, and whether it was confirmed to run for the
    commit it was asked for (see :meth:`~codebase.clients.base.RepoClient.trigger_merge_request_pipeline`
    and :meth:`~codebase.clients.base.RepoClient.trigger_branch_pipeline`)."""

    pipeline: Pipeline
    head_synced: bool


class MergeRequest(BaseModel):
    repo_id: str
    merge_request_id: int
    source_branch: str
    target_branch: str
    title: str
    description: str
    labels: list[str] = Field(default_factory=list)
    web_url: str | None = None
    sha: str | None = None
    author: User
    draft: bool = False
    merged: bool = False
    """Whether the MR/PR is merged. Only populated by ``get_merge_request`` — the fetch path the
    merged-MR skip guard reads. Other construction sites keep the ``False`` default, so do not
    treat it as a source of truth off those paths."""
    closed: bool = False
    """Whether the MR/PR was closed without being merged. Populated only by ``get_merge_request``, as ``merged``."""
    from_fork: bool = False
    """Whether the source branch lives in another repository (a fork, or a head repository since deleted). DAIV never
    pushes to such a merge request: ``source_branch`` names a branch of the fork, not of ``repo_id``."""

    @property
    def working_branch(self) -> str:
        """The branch of ``repo_id`` a run on this merge request works on: its target on one from a fork."""
        return self.target_branch if self.from_fork else self.source_branch


class User(BaseModel):
    id: int
    name: str | None = None
    username: str


class RepoAccessLevel(StrEnum):
    """Effective access tier a platform user holds on a repository, normalized across platforms."""

    READ = "read"
    WRITE = "write"


class RepoMember(BaseModel):
    uid: str
    username: str
    access_level: RepoAccessLevel


class NoteableType(StrEnum):
    """
    Gitlab Noteable Type
    """

    ISSUE = "Issue"
    MERGE_REQUEST = "MergeRequest"


class NoteType(StrEnum):
    DIFF_NOTE = "DiffNote"
    DISCUSSION_NOTE = "DiscussionNote"


class DiffLocation(BaseModel):
    """Where a comment on a merge request's diff was left: ``line`` is ``None`` on a comment on the whole file, and
    ``old_line`` says it counts in the file before the change, as on a removed line."""

    path: str
    line: int | None = None
    old_line: bool = False

    def describe(self) -> str:
        if self.line is None:
            return f"the file `{self.path}`"
        return f"line {self.line}{' (before the change)' if self.old_line else ''} of `{self.path}`"


class Note(BaseModel):
    id: int
    body: str
    author: User
    noteable_type: NoteableType
    system: bool
    resolvable: bool
    resolved: bool | None = None
    type: NoteType | None = None
    hunk: str | None = None


class Issue(BaseModel):
    id: int | None = None
    iid: int | None = None
    title: str
    description: str | None = None
    state: str | None = None
    assignee: User | None = None
    author: User
    labels: list[str] = Field(default_factory=list)


class Deadline:
    """The moment after which a turn of the merge history sync starts no platform call."""

    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._ends = clock() + seconds

    def check(self) -> None:
        """Raises:
        TurnOver: the deadline has passed.
        """
        if self._clock() >= self._ends:
            raise TurnOver


CONTAINER_EMAIL_RE = re.compile(r"daiv@[^@.\s]+")
"""The email git gives the production image's system user: its host is the container's ID, which holds no dot."""


@dataclass(frozen=True)
class BotIdentity:
    """The bot user as the merge history recognizes it: its account's ID, and what its commits carry."""

    uid: str
    email: str
    names: frozenset[str]

    def wrote(self, name: str, email: str) -> bool:
        """Whether a commit by this author is DAIV's."""
        email = email.lower()
        if email and email == self.email.lower():
            return True
        return name in self.names or (name == "daiv" and CONTAINER_EMAIL_RE.fullmatch(email) is not None)


class HistoryState(StrEnum):
    OPEN = "open"
    MERGED = "merged"
    CLOSED = "closed"


class HistoryAccount(BaseModel):
    """A git platform account. ``is_bot`` is the platform's flag, ``None`` when the answer didn't hold it."""

    uid: str
    username: str
    name: str = ""
    email: str = ""
    is_bot: bool | None = None


class HistoryCommit(BaseModel):
    """A commit of a merge request. ``account`` is its author's, which only GitHub names."""

    sha: str
    name: str
    email: str
    authored_at: datetime
    is_merge: bool = False
    account: HistoryAccount | None = None


class CommitAuthor(BaseModel):
    """What one author committed to a merge request; ``commits`` includes the ``merge_commits``."""

    name: str
    email: str
    is_daiv: bool
    commits: int
    merge_commits: int
    account: HistoryAccount | None = None


class DaivCommitRef(BaseModel):
    sha: str
    authored_at: datetime


AUTHOR_MAX_LENGTH = 255


class Authorship(BaseModel):
    """Who committed to a merge request."""

    authors: list[CommitAuthor] = Field(default_factory=list)
    daiv_commits: list[DaivCommitRef] = Field(default_factory=list)

    @classmethod
    def of(cls, commits: Iterable[HistoryCommit], bot: BotIdentity) -> Authorship:
        totals: Counter[tuple[str, str]] = Counter()
        merges: Counter[tuple[str, str]] = Counter()
        accounts: dict[tuple[str, str], HistoryAccount] = {}
        daiv_commits: dict[str, DaivCommitRef] = {}
        for commit in commits:
            key = commit.name[:AUTHOR_MAX_LENGTH], commit.email.lower()[:AUTHOR_MAX_LENGTH]
            totals[key] += 1
            merges[key] += commit.is_merge
            if commit.account is not None:
                accounts.setdefault(key, commit.account)
            if bot.wrote(*key):
                daiv_commits[commit.sha] = DaivCommitRef(sha=commit.sha, authored_at=commit.authored_at)
        authors = [
            CommitAuthor(
                name=name,
                email=email,
                is_daiv=bot.wrote(name, email),
                commits=count,
                merge_commits=merges[name, email],
                account=accounts.get((name, email)),
            )
            for (name, email), count in totals.items()
        ]
        return cls(authors=authors, daiv_commits=list(daiv_commits.values()))


class HistoryItem(BaseModel):
    """A merge request as the platform gives it. ``author`` is ``None`` for a deleted GitHub account, and
    ``authorship`` when the platform needs a call of its own for it."""

    iid: int
    title: str
    state: HistoryState
    author: HistoryAccount | None = None
    assignee: HistoryAccount | None = None
    source_branch: str
    target_branch: str
    head_sha: str = ""
    merge_commit_sha: str = ""
    squash_commit_sha: str = ""
    opened_at: datetime
    merged_at: datetime | None = None
    closed_at: datetime | None = None
    updated_at: datetime
    authorship: Authorship | None = None


class HistoryPage(BaseModel):
    """A page of a repository's merge requests.

    ``resume`` is where the walk goes on, empty on its last page. ``updated_through`` is how far the walk is complete,
    ``None`` while that isn't known. ``as_of``, on the last page, is the time up to which the walk holds every change.
    """

    items: list[HistoryItem]
    resume: str = ""
    updated_through: datetime | None = None
    as_of: datetime | None = None
