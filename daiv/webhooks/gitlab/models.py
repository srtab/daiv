from enum import StrEnum
from typing import Literal

from ninja import Field
from pydantic import BaseModel

from codebase.base import DiffLocation


class MergeRequestAction(StrEnum):
    """
    Gitlab Merge Request Action
    """

    MERGE = "merge"
    OPEN = "open"
    CLOSE = "close"
    REOPEN = "reopen"
    UPDATE = "update"
    APPROVED = "approved"
    UNAPPROVED = "unapproved"


class IssueAction(StrEnum):
    """
    Gitlab Issue Action
    """

    OPEN = "open"
    UPDATE = "update"
    REOPEN = "reopen"
    CLOSE = "close"


class Label(BaseModel):
    title: str


class LabelChange(BaseModel):
    """
    GitLab Label Change - represents previous and current label lists
    """

    previous: list[Label] = Field(default_factory=list)
    current: list[Label] = Field(default_factory=list)


class IssueChanges(BaseModel):
    """
    GitLab Issue Changes - tracks what changed in an issue update event
    """

    labels: LabelChange | None = None


class Issue(BaseModel):
    """
    Gitlab Issue
    """

    id: int
    iid: int
    title: str
    description: str | None
    state: str
    assignee_id: int | None
    action: IssueAction | None = None
    labels: list[Label]
    type: Literal["Issue", "Task"]

    @property
    def label_names(self) -> list[str]:
        return [label.title for label in self.labels]


class MergeRequest(BaseModel):
    """
    Gitlab Merge Request
    """

    id: int
    iid: int
    title: str
    description: str | None = None
    state: str
    work_in_progress: bool | None = None
    source_branch: str
    target_branch: str
    assignee_id: int | None = None
    labels: list[Label] = Field(default_factory=list)
    source_project_id: int | None = None
    target_project_id: int | None = None

    @property
    def label_names(self) -> list[str]:
        return [label.title for label in self.labels]

    @property
    def working_branch(self) -> str:
        """The target branch on a merge request from a fork, as :attr:`codebase.base.MergeRequest.working_branch`."""
        if self.source_project_id is not None and self.source_project_id != self.target_project_id:
            return self.target_branch
        return self.source_branch


class NoteableType(StrEnum):
    """
    Gitlab Noteable Type
    """

    ISSUE = "Issue"
    MERGE_REQUEST = "MergeRequest"


class NoteAction(StrEnum):
    """
    Gitlab Note Action
    """

    UPDATE = "update"
    CREATE = "create"


class Position(BaseModel):
    """
    Where a GitLab diff note was left: a removed line has an ``old_line`` only, and a comment on the whole file no line.
    """

    old_path: str
    new_path: str
    old_line: int | None = None
    new_line: int | None = None

    @property
    def location(self) -> DiffLocation:
        if self.new_line is None and self.old_line is not None:
            return DiffLocation(path=self.old_path, line=self.old_line, old_line=True)
        return DiffLocation(path=self.new_path, line=self.new_line)


class Note(BaseModel):
    """
    Gitlab Note
    """

    id: int
    action: NoteAction
    noteable_type: NoteableType
    noteable_id: int
    discussion_id: str
    note: str
    system: bool
    type: Literal["DiffNote", "DiscussionNote", "Note"] | None = None
    url: str = ""
    position: Position | None = None


class Project(BaseModel):
    """
    Gitlab Project
    """

    id: int
    path_with_namespace: str
    default_branch: str | None = None


class User(BaseModel):
    """
    Gitlab User
    """

    id: int
    name: str
    username: str
    email: str


class PipelineEvent(BaseModel):
    id: int
    iid: int | None = None
    ref: str
    sha: str
    status: str
    source: str | None = None


class MergeRequestEvent(BaseModel):
    """
    Gitlab Merge Request event object_attributes from the merge_request webhook.
    """

    id: int
    iid: int
    title: str
    state: Literal["opened", "closed", "merged", "locked"]
    action: MergeRequestAction | None = None
    source_branch: str
    target_branch: str
    author_id: int
    merged_at: str | None = None
    draft: bool | None = None
    work_in_progress: bool | None = None

    @property
    def is_draft(self) -> bool | None:
        return self.draft if self.draft is not None else self.work_in_progress
