"""Who the commits in the merge history belong to: matches commit authors to git platform accounts, and tells people's
commits from tools'.

GitLab links no commit to an account, so an author is matched when read, by the email, else by a name or username only
one account has. An account that was found or corrected later then applies to the commits already held.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from functools import cached_property

from django.db.models import F, Sum

from codebase.conf import settings as codebase_settings
from codebase.models import MergeRequestAuthorship, PlatformAccount


@dataclass(frozen=True)
class UnmatchedAuthor:
    """A commit author who matches no account, and how many commits they added to DAIV's merge requests, merge commits
    aside."""

    account: PlatformAccount
    name: str
    commits: int


class CommitAuthors:
    """The commit authors of the merge history on the configured platform, as its accounts are now."""

    @cached_property
    def _accounts(self) -> list[PlatformAccount]:
        return list(PlatformAccount.objects.on_platform().platform_accounts().order_by("pk"))  # ty: ignore[missing-attribute]

    @cached_property
    def _by_email(self) -> dict[str, PlatformAccount]:
        found: dict[str, PlatformAccount] = {}
        for account in self._accounts:
            if account.email:
                found.setdefault(account.email.lower(), account)
        return found

    @cached_property
    def _by_name(self) -> dict[str, list[PlatformAccount]]:
        found = defaultdict(list)
        for account in self._accounts:
            for name in {account.name, account.username} - {""}:
                found[name].append(account)
        return dict(found)

    def account_of(self, name: str, email: str) -> PlatformAccount | None:
        """The platform account of a commit author, by email, else by a name or username only one account has."""
        if same_email := self._by_email.get(email.lower()):
            return same_email
        same_name = self._by_name.get(name, [])
        return same_name[0] if len(same_name) == 1 else None

    def is_person(self, name: str, email: str, account: PlatformAccount | None) -> bool:
        """Whether the commits of an author, held under ``account``, count as a person's. An administrator's correction
        decides, of that account or else of the one the author matches; an author nobody knows is a person."""
        if account is not None and account.is_bot_user:
            return False
        matched = self.account_of(name, email) if account is None or account.is_author else None
        for known in (account, matched):
            if known is not None and known.automated_override is not None:
                return not known.automated_override
        if (account is not None and account.is_automated) or (matched is not None and matched.is_bot_user):
            return False
        same_name = self._by_name.get(name, [])
        return email.lower() not in self._tool_emails and not any(known.is_automated for known in same_name)

    @cached_property
    def _tool_emails(self) -> set[str]:
        """Those of the bot user and the automated accounts."""
        return {
            account.email.lower()
            for account in self._accounts
            if account.email and (account.is_automated or account.is_bot_user)
        }

    def without_account(self) -> list[UnmatchedAuthor]:
        """The authors who committed to a merge request DAIV opened and match no account, by name. It leaves out those
        whose commits don't count already, unless an administrator corrected them."""
        added = (
            MergeRequestAuthorship.objects
            .filter(
                merge_request__author__provider=codebase_settings.CLIENT.value,
                merge_request__author__is_bot_user=True,
                account__uid__startswith=PlatformAccount.AUTHOR_PREFIX,
                commits__gt=F("merge_commits"),
            )
            .values("account", "name", "email")
            .annotate(added=Sum(F("commits") - F("merge_commits")))
            .order_by("account", "-added", "name")
        )
        unmatched = [pair for pair in added if self.account_of(pair["name"], pair["email"]) is None]
        accounts = PlatformAccount.objects.in_bulk({pair["account"] for pair in unmatched})
        commits: dict[int, int] = defaultdict(int)
        names: dict[int, str] = {}
        for pair in unmatched:
            account = accounts[pair["account"]]
            is_corrected = account.automated_override is not None
            if is_corrected or self.is_person(pair["name"], pair["email"], account):
                commits[account.pk] += pair["added"]
                names.setdefault(account.pk, pair["name"] or pair["email"].partition("@")[0])
        rows = [UnmatchedAuthor(account=accounts[pk], name=names[pk], commits=total) for pk, total in commits.items()]
        return sorted(rows, key=lambda row: (row.name.lower(), row.account.pk))
