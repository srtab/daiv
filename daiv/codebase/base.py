from __future__ import annotations

from datetime import datetime  # noqa: TC003 - required at runtime by Pydantic
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field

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
