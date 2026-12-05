from typing import Literal

from pydantic import BaseModel
from pydantic.fields import Field

from codebase.base import DiffLocation


class User(BaseModel):
    """
    GitHub User
    """

    id: int
    name: str | None = None
    username: str = Field(alias="login")


class Pusher(BaseModel):
    """
    The person a GitHub push names as its pusher
    """

    name: str = ""


class Repository(BaseModel):
    """
    GitHub Repository
    """

    id: int
    full_name: str
    default_branch: str


class Label(BaseModel):
    """
    GitHub Label
    """

    id: int
    name: str


class Issue(BaseModel):
    """
    GitHub Issue
    """

    id: int
    number: int
    title: str
    state: Literal["open", "closed"]
    labels: list[Label] = Field(default_factory=list)
    pull_request: dict | None = None
    draft: bool = False

    @property
    def label_names(self) -> list[str]:
        return [label.name for label in self.labels]

    def is_pull_request(self) -> bool:
        """
        Check if the issue is a pull request.
        """
        return self.pull_request is not None

    def is_issue(self) -> bool:
        """
        Check if the issue is an issue.
        """
        return not self.is_pull_request()


class IssueChange(BaseModel):
    """
    GitHub Issue Change
    """

    from_value: str = Field(default="", alias="from")


class IssueChanges(BaseModel):
    """
    GitHub Issue Changes
    """

    title: IssueChange
    body: IssueChange


class Comment(BaseModel):
    """
    GitHub Comment
    """

    id: int
    body: str
    user: User
    html_url: str = ""


class ReviewComment(Comment):
    """
    GitHub pull request review comment, on a diff line or on a whole file (``subject_type`` ``file``).
    ``in_reply_to_id`` is the first comment of its thread, which replies go under; ``side`` ``LEFT`` is the file before
    the change. A comment in an outdated thread has no ``line``, only its ``original_line``.
    """

    in_reply_to_id: int | None = None
    path: str
    subject_type: Literal["line", "file"] | None = None
    line: int | None = None
    original_line: int | None = None
    side: Literal["LEFT", "RIGHT"] | None = None

    @property
    def location(self) -> DiffLocation:
        if self.subject_type == "file":
            return DiffLocation(path=self.path)
        line = self.line if self.line is not None else self.original_line
        return DiffLocation(path=self.path, line=line, old_line=self.side == "LEFT")


class Review(BaseModel):
    """
    GitHub Review
    """

    id: int
    user: User
    body: str | None = None


class RefRepository(BaseModel):
    id: int


class Ref(BaseModel):
    """
    GitHub Ref
    """

    ref: str
    sha: str
    repo: RefRepository | None = None


class PullRequest(BaseModel):
    """
    GitHub Pull Request
    """

    id: int
    number: int
    title: str
    state: Literal["open", "closed"]
    draft: bool = False
    merged: bool = False
    merged_at: str | None = None
    head: Ref
    base: Ref
    labels: list[Label] = Field(default_factory=list)
    user: User | None = None

    @property
    def working_branch(self) -> str:
        """The base branch on a pull request from a fork, as :attr:`codebase.base.MergeRequest.working_branch`. A null
        ``head.repo`` is a deleted fork; a payload without ``base.repo`` says nothing of forks."""
        if self.base.repo is not None and (self.head.repo is None or self.head.repo.id != self.base.repo.id):
            return self.base.ref
        return self.head.ref


class WorkflowRun(BaseModel):
    """
    GitHub Actions workflow run.
    """

    id: int
    name: str | None = None
    status: str
    conclusion: str | None = None
    head_branch: str
    head_sha: str
