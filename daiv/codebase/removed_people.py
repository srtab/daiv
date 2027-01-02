"""People removed from the merge history on request: the removal itself, and how the sync recognizes them afterwards.

Of a removed person the history keeps one ``PlatformAccount`` with the platform's user ID and a keyed code for each
address of theirs, and never a name, a username or an address. Someone without an account has ``email:<code>`` for a
user ID. Their commits stay under that account, one row per merge request, so that no figure changes.

Who counts as a person is partly told by names. Where taking a name out would change that answer, for the removed
person or for others with the same name, the row keeps the earlier one (``MergeRequestAuthorship.counts_as_person``).

Nothing here logs: a caller that does must name nobody.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from codebase.base import AUTHOR_MAX_LENGTH, HistoryAccount
from codebase.commit_authors import CommitAuthors
from codebase.conf import settings as codebase_settings
from codebase.models import HistoryMergeRequest, MergeRequestAuthorship, PlatformAccount
from core.encryption import is_current_code, keyed_code

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from django.db.models import QuerySet

    from codebase.base import CommitAuthor
    from codebase.merge_history import AccountStore, PlatformCalls

ROWS_BATCH = 500


class PersonNotRemovableError(Exception):
    """Who the operator named can't be removed. The message is for the operator alone, since it can name people."""


class AddressCodes:
    """The codes that stand for the addresses of removed people."""

    @staticmethod
    def plain(address: str) -> str:
        """``address`` as the history holds it."""
        return address.strip().lower()[:AUTHOR_MAX_LENGTH]

    @classmethod
    def of(cls, address: str) -> str:
        return keyed_code(cls.plain(address))

    @staticmethod
    def _outdated() -> list[PlatformAccount]:
        people = PlatformAccount.objects.on_platform().removed()  # ty: ignore[missing-attribute]
        return [person for person in people if not all(map(is_current_code, person.address_codes))]

    @classmethod
    def are_current(cls) -> bool:
        """Whether every code was made with the secret the instance has now; no other code recognizes anyone."""
        return not cls._outdated()

    @classmethod
    def count_outdated(cls) -> int:
        return sum(not is_current_code(code) for person in cls._outdated() for code in person.address_codes)

    @classmethod
    @transaction.atomic
    def drop_outdated(cls) -> int:
        """Delete the codes made with an earlier secret, and return how many there were."""
        dropped = 0
        for person in cls._outdated():
            current = [code for code in person.address_codes if is_current_code(code)]
            dropped += len(person.address_codes) - len(current)
            person.address_codes = current
            person.save(update_fields=["address_codes"])
        return dropped


class PersonRemoval:
    """What removing ``account`` takes out of the history, worked out when built and written by ``run``. For someone
    removed already, that is what turned out to be theirs since.

    ``address`` is one known to be theirs beside those the history shows, and ``called`` what the platform calls the
    people removed earlier, when the caller has read it.

    Attributes:
        addresses: The person's addresses, which get a code.
        shared_addresses: Those someone else commits under as well; they stay, without a code.
        merge_requests: How many merge requests they opened, are assigned to or committed to.
        commits: How many commits are theirs.
        same_name: The name and address of each commit author left who has a name of theirs.
    """

    def __init__(
        self, account: PlatformAccount, *, address: str = "", called: Mapping[int, HistoryAccount] | None = None
    ) -> None:
        self.account = account
        self._authors = CommitAuthors(called)
        self._rows = list(self._authorship().filter(is_daiv=False))
        self._owners = {row.pk: self._owner(row.name, row.email, row.account) for row in self._rows}
        unlinked = PlatformAccount.objects.filter(
            provider=account.provider, uid__startswith=PlatformAccount.AUTHOR_PREFIX
        ).exclude(pk=account.pk)
        self._author_accounts = {row.pk: row for row in unlinked}
        self._settle_addresses(address)
        codes = {AddressCodes.of(address) for address in self.addresses}
        self._removed_before = {
            row.pk for row in self._author_accounts.values() if row.removed_at and codes & set(row.address_codes)
        }
        for pk in self._removed_before:
            codes |= set(self._author_accounts[pk].address_codes)
        self._codes = codes | set(account.address_codes)
        self._own = [row for row in self._rows if self._is_own(row)]
        self._count()

    def _authorship(self) -> QuerySet[MergeRequestAuthorship]:
        return MergeRequestAuthorship.objects.of_provider(self.account.provider).order_by("pk")  # ty: ignore[missing-attribute]

    def _owner(self, name: str, email: str, account: PlatformAccount | None) -> int | None:
        owner = self._authors.owner_of(name, email, account)
        return owner.pk if owner else None

    def _settle_addresses(self, address: str) -> None:
        mine = self.account.pk
        marker = self.account.removed_marker
        own = {address, self.account.email, *(row.email for row in self._rows if self._owners[row.pk] == mine)}
        own |= {
            row.email
            for row in self._author_accounts.values()
            if not row.removed_at and self._owner(row.name, row.email, None) == mine
        }
        own = {AddressCodes.plain(address) for address in own} - {"", marker}
        others = {row.email for row in self._rows if self._owners[row.pk] not in (None, mine)}
        others |= set(self._authorship().filter(is_daiv=True, email__in=own).values_list("email", flat=True))
        others |= {address for address in own if self._owner("", address, None) not in (None, mine)}
        self.addresses = sorted(own - others)
        self.shared_addresses = sorted(own & others)

    def _is_own(self, row: MergeRequestAuthorship) -> bool:
        owner = self._owners[row.pk]
        if owner is None:
            return row.email in self.addresses
        return owner == self.account.pk or owner in self._removed_before

    def _count(self) -> None:
        named = HistoryMergeRequest.objects.filter(Q(author=self.account) | Q(assignee=self.account))
        committed = {row.merge_request_id for row in self._own}
        self.merge_requests = len(committed.union(named.values_list("pk", flat=True)))
        self.commits = sum(row.commits for row in self._own)
        own = {row.pk for row in self._own}
        self._names = {self.account.name, self.account.username, *(row.name for row in self._own)} - {""}
        names = {name.casefold() for name in self._names}
        left = [row for row in self._rows if row.pk not in own and row.name.casefold() in names]
        self.same_name = sorted({(row.name, row.email) for row in left})

    @property
    def has_daiv_user(self) -> bool:
        from allauth.socialaccount.models import SocialAccount

        if SocialAccount.objects.filter(provider=self.account.provider, uid=self.account.uid).exists():
            return True
        users = get_user_model().objects
        return any(users.filter(email__iexact=address).exists() for address in self.addresses)

    @transaction.atomic
    def run(self) -> None:
        authors = CommitAuthors()
        answers = {row.pk: authors.counts_as_person(row) for row in self._rows}
        answers |= self._merge_rows(answers)
        self._merge_author_accounts()
        self._strip_account()
        self._keep_answers(answers)

    def _merge_rows(self, answers: Mapping[int, bool]) -> dict[int, bool]:
        """Leave one row without a name per merge request, and return its answer: whether any of those it replaces
        counted with a commit that isn't a merge commit."""
        by_merge_request = defaultdict(list)
        for row in self._own:
            by_merge_request[row.merge_request_id].append(row)
        left, replaced, merged = [], [], {}
        for rows in by_merge_request.values():
            first, *rest = rows
            added = [row for row in rows if row.commits > row.merge_commits]
            merged[first.pk] = any(answers[row.pk] for row in added or rows)
            first.name, first.email, first.account = "", self.account.removed_marker, self.account
            first.commits = sum(row.commits for row in rows)
            first.merge_commits = sum(row.merge_commits for row in rows)
            left.append(first)
            replaced += [row.pk for row in rest]
        for start in range(0, len(replaced), ROWS_BATCH):
            MergeRequestAuthorship.objects.filter(pk__in=replaced[start : start + ROWS_BATCH]).delete()
        fields = ["name", "email", "account", "commits", "merge_commits"]
        MergeRequestAuthorship.objects.bulk_update(left, fields, batch_size=ROWS_BATCH)
        return merged

    def _merge_author_accounts(self) -> None:
        """Delete the person's rows without a platform account. One that others commit under too only loses the name."""
        theirs = [
            row
            for row in self._author_accounts.values()
            if row.pk in self._removed_before
            or (not row.removed_at and (row.name in self._names or AddressCodes.plain(row.email) in self.addresses))
        ]
        for row in theirs:
            if (remaining := row.authorship.first()) is None:
                row.delete()
            elif self._owner(row.name, row.email, None) == self.account.pk:
                row.name = remaining.name
                row.save(update_fields=["name"])

    def _strip_account(self) -> None:
        account = self.account
        if account.is_author and account.removed_at is None:
            account.uid = PlatformAccount.author_uid("", AddressCodes.of(account.email))
        account.name = account.username = account.email = ""
        account.removed_at = account.removed_at or timezone.now()
        account.address_codes = sorted(self._codes)
        account.save(update_fields=["uid", "name", "username", "email", "removed_at", "address_codes"])

    def _keep_answers(self, answers: Mapping[int, bool]) -> None:
        authors = CommitAuthors()
        changed = []
        for row in self._authorship().filter(is_daiv=False):
            answer = answers[row.pk]
            settled = None if authors.is_person(row.name, row.email, row.account) == answer else answer
            if settled != row.counts_as_person:
                row.counts_as_person = settled
                changed.append(row)
        MergeRequestAuthorship.objects.bulk_update(changed, ["counts_as_person"], batch_size=ROWS_BATCH)


class PersonLookup:
    """Finds the one person an operator names by username, address or platform user ID, in what the history holds."""

    ID_PREFIX = "id:"

    def __init__(self, identifier: str) -> None:
        self._identifier = identifier.strip()
        self._address = AddressCodes.plain(identifier)

    def find(self) -> PlatformAccount:
        """
        Raises:
            PersonNotRemovableError: nobody matches, several do, or the match is the bot user or removed already.
        """
        found = self._by_user_id() if self._identifier.startswith(self.ID_PREFIX) else self._by_anything()
        if any(account.is_bot_user for account in found):
            raise PersonNotRemovableError("That is the bot user, whose work the history is about. It can't be removed.")
        if len(found) > 1:
            listed = "".join(
                f"\n  {self.ID_PREFIX}{account.uid}  {account.username}  {account.name}" for account in found
            )
            raise PersonNotRemovableError(f"Several accounts match. Name one by its user ID:{listed}")
        if not found:
            raise PersonNotRemovableError("Nobody in the merge history matches.")
        if found[0].removed_at:
            raise PersonNotRemovableError("That person is removed already.")
        return found[0]

    def _by_user_id(self) -> list[PlatformAccount]:
        uid = self._identifier.removeprefix(self.ID_PREFIX)
        return list(PlatformAccount.objects.on_platform().platform_accounts().filter(uid=uid))  # ty: ignore[missing-attribute]

    def _by_anything(self) -> list[PlatformAccount]:
        if not self._identifier:
            return []
        accounts = PlatformAccount.objects.on_platform()  # ty: ignore[missing-attribute]
        called = Q(uid=self._identifier) | Q(username__iexact=self._identifier) | Q(email__iexact=self._identifier)
        found = {account.pk: account for account in accounts.platform_accounts().filter(called)}
        held = MergeRequestAuthorship.objects.of_provider(codebase_settings.CLIENT.value)  # ty: ignore[missing-attribute]
        commits = held.filter(email=self._address)
        if commits.filter(is_daiv=True).exists():
            raise PersonNotRemovableError("DAIV's own commits carry that address. The bot user can't be removed.")
        authors = CommitAuthors()
        for row in commits:
            if owner := authors.owner_of(row.name, row.email, row.account):
                found[owner.pk] = owner
        if found:
            return list(found.values())
        without_account = accounts.filter(
            uid=PlatformAccount.author_uid("", self._address), email__iexact=self._address
        )
        return list(without_account) or self._removed()

    def _removed(self) -> list[PlatformAccount]:
        code = AddressCodes.of(self._address)
        people = PlatformAccount.objects.on_platform().removed()  # ty: ignore[missing-attribute]
        return [person for person in people if code in person.address_codes][:1]


class RemovedPeople:
    """The removed people as one turn of the sync recognizes them, so that nothing of theirs is stored again.

    What the platform calls them is read into memory once a turn and never written.
    """

    def __init__(self) -> None:
        self._called: dict[int, HistoryAccount] = {}
        self._erased: set[int] = set()
        self.load()

    def load(self) -> None:
        """Read the removed people from the database, and forget what the platform calls anyone who isn't there."""
        people = list(PlatformAccount.objects.on_platform().removed())  # ty: ignore[missing-attribute]
        self._by_uid = {person.uid: person for person in people}
        self._by_code: dict[str, PlatformAccount] = {}
        for person in people:
            for code in person.address_codes:
                self._by_code.setdefault(code, person)
        held = {person.pk for person in people}
        self._called = {pk: called for pk, called in self._called.items() if pk in held}

    def read(self, platform: PlatformCalls) -> None:
        """Read what the platform calls each of them now, and erase what the history still holds under that name or
        address; does nothing once that is done for every one. All are read first, since a name two of them have is
        neither's."""
        people = [person for person in self._by_uid.values() if not person.is_author]
        for person in people:
            if person.pk not in self._called:
                account = platform.call(platform.client.get_platform_account, person.uid)
                self._called[person.pk] = account or HistoryAccount(uid=person.uid, username="")
        for person in people:
            if person.pk not in self._erased:
                called, view = self._called[person.pk], CommitAuthors(self._called)
                self._remember(person, called.email, view)
                self._erase_named(person, {called.name, called.username} - {""}, view)
                self._erased.add(person.pk)

    def take_in(self, account: HistoryAccount, accounts: AccountStore) -> None:
        """Remove ``account`` too when its public address is that of a removed person."""
        if account.uid not in self._by_uid and self._has_code(account.email):
            self._remove_too(account, account.email, accounts)

    def recognize(
        self, authors: Iterable[CommitAuthor], accounts: AccountStore
    ) -> dict[tuple[str, str], PlatformAccount]:
        """The removed person behind each of ``authors`` who is one, by name and email. An address seen for the first
        time gets a code, and an account the platform links to a removed address is removed too."""
        if not self._by_uid:
            return {}
        authors = list(authors)
        found = self._find(authors, accounts)
        # A new code can tell who another author of the same merge request is.
        while self._learn(found, authors):
            found = self._find(authors, accounts)
        return found

    def _find(self, authors: list[CommitAuthor], accounts: AccountStore) -> dict[tuple[str, str], PlatformAccount]:
        # Removing a linked account can take in the person another author would be recognized as.
        linked_first = sorted((author for author in authors if not author.is_daiv), key=lambda a: a.account is None)
        people = {(author.name, author.email): self._person(author, accounts) for author in linked_first}
        return {author: person for author, person in people.items() if person is not None}

    def _learn(self, found: Mapping[tuple[str, str], PlatformAccount], authors: list[CommitAuthor]) -> bool:
        """Keep a code of each address ``found`` shows for the first time, and return whether there was one."""
        new = {email: person for (_name, email), person in found.items() if email and not self._has_code(email)}
        if not new:
            return False
        view = CommitAuthors(self._called)
        owners = [(author.email, self._owner(author, found, view)) for author in authors]
        return any(
            self._remember(person, email, view)
            for email, person in new.items()
            if all(owner in (None, person.pk) for address, owner in owners if address == email)
        )

    def _person(self, author: CommitAuthor, accounts: AccountStore) -> PlatformAccount | None:
        if author.account is not None:
            if person := self._by_uid.get(author.account.uid):
                return person
            return self._remove_too(author.account, author.email, accounts) if self._has_code(author.email) else None
        if self._has_code(author.email):
            return self._by_code[AddressCodes.of(author.email)]
        if not self._is_called(author.name, author.email):
            return None
        owner = CommitAuthors(self._called).account_of(author.name, author.email)
        return self._by_uid.get(owner.uid) if owner else None

    def _is_called(self, name: str, email: str) -> bool:
        """Whether a removed person goes by this name or address; cheap, and true for namesakes as well."""
        return any(
            (name and name in (called.name, called.username)) or (email and email == called.email.lower())
            for called in self._called.values()
        )

    @staticmethod
    def _owner(
        author: CommitAuthor, found: Mapping[tuple[str, str], PlatformAccount], view: CommitAuthors
    ) -> int | str | None:
        if author.is_daiv:
            return "daiv"
        if person := found.get((author.name, author.email)):
            return person.pk
        if author.account is not None:
            return author.account.uid
        owner = view.account_of(author.name, author.email)
        return owner.pk if owner else None

    def _has_code(self, address: str) -> bool:
        return bool(address and self._by_code) and AddressCodes.of(address) in self._by_code

    def _remember(self, person: PlatformAccount, address: str, view: CommitAuthors) -> bool:
        """Keep a code of a new address of ``person`` and erase what is held under it, unless someone else commits
        under it as well. Returns whether it got a code."""
        address = AddressCodes.plain(address)
        if not address or self._has_code(address):
            return False
        # Removing an account loads the people again, and saving an older copy would lose codes.
        person = self._by_uid[person.uid]
        holder = view.account_of("", address)
        if holder is not None and holder.pk != person.pk:
            return False
        held = list(MergeRequestAuthorship.objects.of_provider(person.provider).filter(email=address))  # ty: ignore[missing-attribute]
        if held:
            owners = [view.owner_of(row.name, row.email, row.account) for row in held]
            is_shared = any(row.is_daiv for row in held) or any(owner not in (None, person) for owner in owners)
            if not is_shared:
                self._erase(person, address)
            return self._has_code(address)
        code = AddressCodes.of(address)
        person.address_codes = [*person.address_codes, code]
        person.save(update_fields=["address_codes"])
        self._by_code[code] = person
        return True

    def _erase_named(self, person: PlatformAccount, names: set[str], view: CommitAuthors) -> None:
        """Erase the commits held under ``names``, where the name makes them those of ``person``."""
        held = MergeRequestAuthorship.objects.of_provider(person.provider).filter(is_daiv=False, name__in=names)  # ty: ignore[missing-attribute]
        if any(view.owner_of(row.name, row.email, row.account) == person for row in held):
            self._erase(self._by_uid[person.uid], "")

    def _erase(self, account: PlatformAccount, address: str) -> None:
        PersonRemoval(account, address=address, called=self._called).run()
        self.load()

    def _remove_too(self, account: HistoryAccount, address: str, accounts: AccountStore) -> PlatformAccount | None:
        row = PlatformAccount.objects.get(pk=accounts.store([account])[account.uid])
        if row.is_bot_user:
            return None
        self._erase(row, address)
        self._called[row.pk] = account
        return self._by_uid[row.uid]

    def without_address(self, address: str) -> str:
        """``address``, which a commit of DAIV's carries, or nothing when it is a removed person's."""
        return "" if self._has_code(address) else address

    def kept_answers(self, row: HistoryMergeRequest) -> dict[tuple[str, str], bool]:
        """The answers to carry over when the authorship of ``row`` is written again, by name and email. A removed
        person's isn't one: their row sums up all their commits, so new ones can change it."""
        if not self._by_uid:
            return {}
        settled = row.authorship.exclude(counts_as_person=None).filter(account__removed_at=None)  # ty: ignore[missing-attribute]
        return {(held.name, held.email): held.counts_as_person for held in settled}

    def settled(self, authors: list[CommitAuthor], row: MergeRequestAuthorship) -> bool | None:
        """The answer ``row`` has to keep, which holds the commits of ``authors``: whether they would count as a
        person's if nobody had been removed. Empty when reading the row gives the same one."""
        is_removed = any(row.account_id == person.pk for person in self._by_uid.values())
        if not is_removed and not any(self._is_called(author.name, author.email) for author in authors):
            return None
        account: PlatformAccount = row.account  # ty: ignore[invalid-assignment]
        view = CommitAuthors(self._called)
        added = [author for author in authors if author.commits > author.merge_commits] or authors
        answer = any(view.is_person(author.name, author.email, self._held_under(author, account)) for author in added)
        return None if CommitAuthors().is_person(row.name, row.email, account) == answer else answer

    @staticmethod
    def _held_under(author: CommitAuthor, account: PlatformAccount) -> PlatformAccount:
        """The account the commits would be under if the person hadn't been removed."""
        if account.removed_at is None or account.is_author or author.account is not None:
            return account
        unlinked = PlatformAccount(
            provider=account.provider,
            uid=PlatformAccount.author_uid(author.name, author.email),
            name=author.name,
            email=author.email,
        )
        unlinked.detect()
        return unlinked
