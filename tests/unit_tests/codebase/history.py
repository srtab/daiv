"""Builders the merge history's tests share."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from codebase.base import Authorship, BotIdentity, HistoryAccount, HistoryCommit, HistoryItem, HistoryState
from codebase.models import HistoryMergeRequest, MergeHistorySync, MergeRequestAuthorship, PlatformAccount

if TYPE_CHECKING:
    from collections.abc import Iterable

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
        "title": f"Change {iid}",
        "state": HistoryState(state),
        "author": ADA,
        "source_branch": f"feature-{iid}",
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
        "source_branch": "feature",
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
