"""The lists of the **Accounts that count** page: the accounts left out of the impact figures as automated, those that
count, and the commit authors who match no account.

No list holds an email address: GitLab doesn't tell whose it is, and an account's name can be one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING

from django.core.paginator import Paginator
from django.db.models import Count, F, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce, Lower, NullIf
from django.utils.formats import date_format
from django.utils.timezone import localtime
from django.utils.translation import gettext

from codebase.base import HistoryState
from codebase.commit_authors import CommitAuthors
from codebase.models import HistoryMergeRequest, PlatformAccount

if TYPE_CHECKING:
    from django.core.paginator import Page
    from django.db.models import QuerySet

ACCOUNTS_PER_PAGE = 50
EMAIL_RE = re.compile(r"([^\s@<>]+)@[^\s@<>]+")


def without_emails(text: str) -> str:
    """``text`` with only what stands before the ``@`` of each email address."""
    return EMAIL_RE.sub(r"\1", text)


@dataclass(frozen=True)
class AccountRow:
    """An account or commit author with its switch. ``count`` is its merged merge requests, or an author's commits."""

    account: PlatformAccount
    name: str
    count: int

    @classmethod
    def of(cls, account: PlatformAccount, name: str, count: int) -> AccountRow:
        return cls(account=account, name=without_emails(name), count=count)

    @property
    def username(self) -> str:
        return without_emails(self.account.username)

    @property
    def counts(self) -> bool:
        return not self.account.is_automated

    @property
    def reason(self) -> str:
        """Why the account is left out, or who had it count; an administrator's choice replaces what DAIV detected."""
        account = self.account
        if account.automated_override is None:
            return account.get_detected_reason_display()
        when = date_format(localtime(account.override_at), "DATE_FORMAT")
        if account.automated_override:
            return gettext("Left out by an administrator, %(date)s") % {"date": when}
        return gettext("Counted by an administrator, %(date)s") % {"date": when}


class ImpactAccounts:
    """The page's lists for one search and one page of **Counted**."""

    def __init__(self, query: str = "", page: str | int | None = 1) -> None:
        self.query = query.strip()
        self._page = page

    @staticmethod
    def _accounts() -> QuerySet[PlatformAccount]:
        return PlatformAccount.objects.correctable().platform_accounts()  # ty: ignore[missing-attribute]

    def _found(self) -> QuerySet[PlatformAccount]:
        found = Q(name__icontains=self.query) | Q(username__icontains=self.query)
        merged = (
            HistoryMergeRequest.objects
            .filter(author=OuterRef("pk"), state=HistoryState.MERGED, merged_at__gte=F("sync__history_since"))
            .order_by()
            .values("author")
            .annotate(total=Count("pk"))
            .values("total")
        )
        return (
            self
            ._accounts()
            .filter(found if self.query else Q())
            .annotate(merged=Coalesce(Subquery(merged), 0), shown_name=Coalesce(NullIf("name", Value("")), "username"))
            .order_by(Lower("shown_name"), "pk")
        )

    @staticmethod
    def _rows(accounts) -> list[AccountRow]:
        return [AccountRow.of(account, account.shown_name, account.merged) for account in accounts]

    @cached_property
    def left_out(self) -> list[AccountRow]:
        return self._rows(self._found().automated())  # ty: ignore[missing-attribute]

    @cached_property
    def page_obj(self) -> Page:
        return Paginator(self._found().not_automated(), ACCOUNTS_PER_PAGE).get_page(self._page)  # ty: ignore[missing-attribute]

    @cached_property
    def counted(self) -> list[AccountRow]:
        return self._rows(self.page_obj)

    @property
    def counted_total(self) -> int:
        return self.page_obj.paginator.count

    @property
    def is_paginated(self) -> bool:
        return self.page_obj.has_other_pages()

    @cached_property
    def _all_authors(self) -> list[AccountRow]:
        return [
            AccountRow.of(author.account, author.name, author.commits) for author in CommitAuthors().without_account()
        ]

    @cached_property
    def authors(self) -> list[AccountRow]:
        return [row for row in self._all_authors if self.query.lower() in row.name.lower()]

    @property
    def total(self) -> int:
        return len(self.left_out) + self.counted_total + len(self.authors)

    @cached_property
    def has_history(self) -> bool:
        return bool(self.total or self._accounts().exists() or self._all_authors)
