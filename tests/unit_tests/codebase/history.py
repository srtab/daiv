"""Builders the merge history's tests share."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from django.db import models
from django.utils import timezone

from dashboard.impact import ImpactReport
from gitlab.exceptions import GitlabGetError, GitlabHttpError

from codebase.base import (
    Authorship,
    BotIdentity,
    GitPlatform,
    HistoryAccount,
    HistoryCommit,
    HistoryItem,
    HistoryPage,
    HistoryState,
    Repository,
)
from codebase.models import (
    DaivCommit,
    HistoryMergeRequest,
    MergeHistoryState,
    MergeHistorySync,
    MergeRequestAuthorship,
    PlatformAccount,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from codebase.base import Deadline

BOT = BotIdentity(uid="1", email="bot@example.com", names=frozenset({"daiv-bot"}))
START = datetime(2026, 6, 10, 12, tzinfo=UTC)
ADA = HistoryAccount(uid="7", username="ada", name="Ada")
BOT_ACCOUNT = HistoryAccount(uid="1", username="daiv-bot", name="DAIV")


def mail(name: str) -> str:
    return f"{name}@example.com"


def commit(sha: str = "c1", name: str = "Ada", email: str = "ada@example.com", **fields) -> HistoryCommit:
    return HistoryCommit(**({"sha": sha, "name": name, "email": email, "authored_at": START} | fields))


def authorship(*commits: HistoryCommit) -> Authorship:
    return Authorship.of(commits, BOT)


def item(iid: int = 1, state: str = "merged", updated_at: datetime = START, **fields) -> HistoryItem:
    defaults = {
        "iid": iid,
        "state": HistoryState(state),
        "author": ADA,
        "target_branch": "main",
        "head_sha": f"head-{iid}",
        "opened_at": updated_at,
        "merged_at": updated_at if state == "merged" else None,
        "closed_at": updated_at if state == "closed" else None,
        "updated_at": updated_at,
    }
    return HistoryItem(**(defaults | fields))


def account(uid: str, username: str = "", **fields) -> PlatformAccount:
    row = PlatformAccount(
        **({"provider": "gitlab", "uid": uid, "username": username, "is_platform_bot": False} | fields)
    )
    row.detect()
    row.save()
    return row


def author(name: str, email: str) -> PlatformAccount:
    """A commit author the platform names no account for."""
    return account(PlatformAccount.author_uid(name, email), name=name, email=email)


def merge_request(sync: MergeHistorySync, iid: int, by: PlatformAccount | None, **fields) -> HistoryMergeRequest:
    defaults = {
        "state": "merged",
        "target_branch": "main",
        "opened_at": START,
        "merged_at": START,
        "updated_at": START,
        "head_sha": f"head-{iid}",
        "authorship_sha": f"head-{iid}",
    }
    return HistoryMergeRequest.objects.create(sync=sync, iid=iid, author=by, **(defaults | fields))


def commits_by(row: HistoryMergeRequest, authors: Iterable[tuple[PlatformAccount, str, str, int, int]]) -> None:
    for by, name, email, commits, merge_commits in authors:
        MergeRequestAuthorship.objects.create(
            merge_request=row, account=by, name=name, email=email, commits=commits, merge_commits=merge_commits
        )


def report_parts(now: datetime) -> dict:
    """Every part of the Impact report, to compare the figures before and after a change."""
    report = ImpactReport(now).load()
    parts = ("state", "periods", "delivery", "outcomes", "cost", "coverage", "repositories")
    return {part: getattr(report, part) for part in parts}


def held_texts() -> str:
    """Every text and JSON value the merge history holds, in lower case."""
    held = []
    for model in (
        MergeHistoryState,
        MergeHistorySync,
        HistoryMergeRequest,
        MergeRequestAuthorship,
        DaivCommit,
        PlatformAccount,
    ):
        texts = (models.CharField, models.TextField, models.JSONField)
        names = [column.attname for column in model._meta.concrete_fields if isinstance(column, texts)]
        held += [str(value) for row in model.objects.values_list(*names) for value in row] if names else []
    return "\n".join(held).lower()


DOWN = GitlabHttpError("down", response_code=502)
GONE = GitlabGetError("not found", response_code=404)


@dataclass
class Project:
    pk: int
    path: str
    items: list[HistoryItem] = field(default_factory=list)
    default_branch: str = "main"
    refused: Exception | None = None
    walk_error: Exception | None = None


class FakePlatform:
    """The merge history's side of a ``RepoClient``. Every call moves the clock on by ``seconds``."""

    git_platform = GitPlatform.GITLAB
    bot_identity = BOT
    page_size = 1

    def __init__(self) -> None:
        self.projects: list[Project] = []
        self.opened: list[tuple[str, datetime]] = []
        self.commits: dict[tuple[str, int], Authorship | Exception] = {}
        self.bots: set[str] = set()
        self.accounts: dict[str, HistoryAccount | Exception | None] = {}
        self.listing_error: Exception | None = None
        self.now = 0.0
        self.seconds = 0.0
        self.calls: list[tuple] = []

    def _call(self, *call) -> None:
        self.calls.append((*call, self.now))
        self.now += self.seconds

    def called(self, name: str) -> list[tuple]:
        return [call[1:-1] for call in self.calls if call[0] == name]

    def project(self, path: str) -> Project:
        return next(project for project in self.projects if project.path == path)

    def get_repository(self, ref: str) -> Repository:
        self._call("repository", ref)
        project = next((project for project in self.projects if ref in (str(project.pk), project.path)), None)
        if project is None:
            raise GONE
        if project.refused:
            raise project.refused
        return Repository(
            pk=project.pk,
            slug=project.path,
            name=project.path,
            clone_url="",
            html_url="",
            default_branch=project.default_branch,
            git_platform=GitPlatform.GITLAB,
        )

    def iter_merge_request_history(
        self, repo_id: str, *, updated_since: datetime, resume: str = ""
    ) -> Iterator[HistoryPage]:
        project = self.project(repo_id)
        start, since = resume.split("|") if resume else ("0", updated_since.isoformat())
        start, updated_since = int(start), datetime.fromisoformat(since)
        while True:
            items = sorted(project.items, key=lambda item: item.updated_at)
            items = [item for item in items if item.updated_at >= updated_since]
            self._call("page", repo_id, start)
            if project.walk_error:
                raise project.walk_error
            shown = items[start : start + self.page_size]
            start += self.page_size
            ended = start >= len(items)
            yield HistoryPage(
                items=shown,
                resume="" if ended else f"{start}|{since}",
                updated_through=shown[-1].updated_at if shown else None,
                as_of=timezone.now() if ended else None,
            )
            if ended:
                return

    def get_merge_request_authorship(self, repo_id: str, merge_request_id: int, *, deadline: Deadline) -> Authorship:
        self._call("commits", repo_id, merge_request_id)
        answer = self.commits.get((repo_id, merge_request_id), authorship(commit()))
        if isinstance(answer, Exception):
            raise answer
        return answer

    def iter_bot_merge_requests(self, *, opened_since: datetime | None = None) -> Iterator[list[tuple[str, datetime]]]:
        self._call("listing", opened_since)
        if self.listing_error:
            raise self.listing_error
        yield [row for row in sorted(self.opened, key=lambda row: row[1]) if not opened_since or row[1] >= opened_since]

    def get_platform_account(self, uid: str) -> HistoryAccount | None:
        self._call("account", uid)
        answer = self.accounts.get(uid, HistoryAccount(uid=uid, username="", is_bot=uid in self.bots))
        if isinstance(answer, Exception):
            raise answer
        return answer
