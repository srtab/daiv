"""The merge history: every merge request of the repositories DAIV worked in, mirrored from the git platform.

``sync_merge_history_cron_task`` runs one ``MergeHistoryTurn`` every two minutes. A turn first goes on listing the bot
user's merge requests (``BotListing``), which gives DAIV's start and the repositories to track, then fetches the
repositories that are due, longest due first (``RepositoryFetch``). The first fetch and the upkeep are one operation:
everything updated since a point in time.

A turn starts no platform call after ``TURN_SECONDS`` and its client never waits, so it ends within a minute and a run
that waits for its worker goes next. Each page is saved with its position, so the next turn goes on from there.

The rows hold what the platform said. Which accounts are automated and which branches count is decided when read.
Nothing is stored of people who were removed (``codebase.removed_people``), and a repository the platform refuses for
``KEPT_WHEN_REFUSED`` loses its history. No log line holds a name, a username or an address.
"""

from __future__ import annotations

import logging
import traceback
from collections import defaultdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from codebase.base import AUTHOR_MAX_LENGTH, Deadline, HistoryAccount
from codebase.clients import RepoClient
from codebase.clients.base import (
    PLATFORM_ERRORS,
    is_rate_limited,
    is_refused,
    is_transient_platform_error,
    platform_error_text,
)
from codebase.exceptions import PlatformRateLimitedError, RepositoryCodeHiddenError, TurnOver
from codebase.models import (
    DaivCommit,
    HistoryMergeRequest,
    MergeHistoryState,
    MergeHistorySync,
    MergeRequestAuthorship,
    PlatformAccount,
)
from codebase.removed_people import AddressCodes, RemovedPeople

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from django.db.models import QuerySet

    from codebase.base import Authorship, CommitAuthor, HistoryItem, HistoryPage, Repository
    from codebase.models import PlatformAccountQuerySet

logger = logging.getLogger("daiv.tasks")

TURN_SECONDS = 30
FULL_LISTING_EVERY = timedelta(days=1)
UPKEEP_EVERY = timedelta(hours=6)
RETRY_AFTER = timedelta(minutes=10)
UPDATE_OVERLAP = timedelta(minutes=10)
COMMITS_BATCH = 100
KEPT_WHEN_REFUSED = timedelta(days=30)


class PlatformOutError(Exception):
    """The platform fails for more than what the sync asked for, so the turn ends."""


class RepositoryRefusedError(Exception):
    """The platform answers 403 or 404 for the repository itself, or hides its code."""


TURN_ENDS = (TurnOver, PlatformRateLimitedError, PlatformOutError)


def log_failure(err: BaseException, message: str, *args: Any) -> None:
    """An outage heals by itself, so it is a warning; anything else is an operator's to look at.

    The error goes in without ``exc_info``, whose frames Sentry sends with their variables, and its message only when it
    is the platform's: a database error quotes the row. Both hold people's names and addresses.
    """
    if is_transient_platform_error(err):
        logger.warning("%s (%s)", message % args, type(err).__name__)
    else:
        raised_at = "".join(traceback.format_tb(err.__traceback__))
        said = platform_error_text(err) if isinstance(err, PLATFORM_ERRORS) else ""
        logger.error(message + ": %s %s\n%s", *args, type(err).__name__, said, raised_at)  # noqa: G003


class PlatformCalls:
    """The git platform as one turn calls it: never after the deadline, noting when it last answered."""

    def __init__(self, client: RepoClient, deadline: Deadline) -> None:
        self.client = client
        self.deadline = deadline
        self.reached_at: datetime | None = None

    def call[T](self, method: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        self.deadline.check()
        try:
            answer = method(*args, **kwargs)
        except Exception as err:
            if is_rate_limited(err):
                raise PlatformRateLimitedError(platform_error_text(err)) from err
            if is_refused(err):
                self.reached_at = timezone.now()
            raise
        self.reached_at = timezone.now()
        return answer


class AccountStore:
    """Stores platform accounts and commit authors. It never touches an administrator's correction, or a bot flag that
    was read already."""

    FIELDS = ("username", "name", "email", "is_bot_user", "is_platform_bot", "detected_reason")

    def __init__(self, provider: str, bot_uid: str) -> None:
        self._provider = provider
        self._bot_uid = bot_uid
        self._given_up: set[int] = set()

    def store(self, accounts: Iterable[HistoryAccount]) -> dict[str, int]:
        """The primary key of each account's row, by ``uid``."""
        wanted = {account.uid: account for account in accounts}
        rows = {row.uid: row for row in PlatformAccount.objects.filter(provider=self._provider, uid__in=wanted)}
        new, changed = [], []
        for uid, account in wanted.items():
            row = rows.get(uid) or PlatformAccount(provider=self._provider, uid=uid)
            if row.removed_at:
                continue
            before = self._values(row)
            self._fill(row, account)
            if row.pk is None:
                new.append(row)
            elif self._values(row) != before:
                changed.append(row)
        PlatformAccount.objects.bulk_create(new)
        PlatformAccount.objects.bulk_update(changed, self.FIELDS)
        return {row.uid: row.pk for row in (*rows.values(), *new)}

    def _values(self, row: PlatformAccount) -> list[Any]:
        return [getattr(row, field) for field in self.FIELDS]

    def _fill(self, row: PlatformAccount, account: HistoryAccount) -> None:
        for field in ("username", "name", "email"):
            if value := getattr(account, field):
                setattr(row, field, value[:AUTHOR_MAX_LENGTH])
        row.is_bot_user = row.uid == self._bot_uid
        if row.is_platform_bot is None:
            row.is_platform_bot = account.is_bot
        row.detect()

    def unread(self) -> PlatformAccountQuerySet:
        """The accounts whose bot flag DAIV hasn't read yet, but those it gave up on."""
        return (
            PlatformAccount.objects
            .platform_accounts()  # ty: ignore[missing-attribute]
            .filter(provider=self._provider, is_platform_bot=None, is_bot_user=False, removed_at=None)
            .exclude(pk__in=self._given_up)
            .order_by("pk")
        )

    def give_up_on(self, row: PlatformAccount) -> None:
        """Leave ``row`` to the next turn."""
        self._given_up.add(row.pk)

    def delete_left_over(self) -> None:
        """Delete the accounts nothing in the history refers to, but the bot user's and those of removed people. Commits
        the platform links to no account refer to those with their author's address, name or username; any commit does
        to an automated one, which tells that it isn't a person's."""
        committed = MergeRequestAuthorship.objects.filter(account=OuterRef("pk"))
        opened = HistoryMergeRequest.objects.filter(author=OuterRef("pk"))
        assigned = HistoryMergeRequest.objects.filter(assignee=OuterRef("pk"))
        accounts = PlatformAccount.objects.filter(provider=self._provider, is_bot_user=False, removed_at=None)
        unreferenced = list(accounts.filter(~Exists(committed), ~Exists(opened), ~Exists(assigned)))
        if not unreferenced:
            return
        commits = MergeRequestAuthorship.objects.filter(account__provider=self._provider)
        by_anyone = self._signs(commits)
        without_account = self._signs(commits.filter(account__uid__startswith=PlatformAccount.AUTHOR_PREFIX))
        left_over = [
            row.pk
            for row in unreferenced
            if row.is_author
            or {("name", row.name), ("name", row.username), ("email", row.email.lower())}.isdisjoint(
                by_anyone if row.is_automated else without_account
            )
        ]
        PlatformAccount.objects.filter(pk__in=left_over).delete()

    @staticmethod
    def _signs(commits: QuerySet[MergeRequestAuthorship]) -> set[tuple[str, str]]:
        """The names and addresses on ``commits``."""
        pairs = commits.values_list("name", "email").distinct()
        return {sign for name, email in pairs for sign in (("name", name), ("email", email)) if sign[1]}


class HistoryRows:
    """Writes merge requests, and who committed to them, into the history of one repository."""

    ITEM_FIELDS = (
        "state",
        "target_branch",
        "opened_at",
        "merged_at",
        "closed_at",
        "updated_at",
        "head_sha",
        "merge_commit_sha",
        "squash_commit_sha",
    )

    def __init__(
        self, sync: MergeHistorySync, accounts: AccountStore, removed: RemovedPeople, daiv_start: datetime
    ) -> None:
        self._sync = sync
        self._accounts = accounts
        self._removed = removed
        self._daiv_start = daiv_start

    def save(self, items: Iterable[HistoryItem]) -> None:
        by_iid = {item.iid: item for item in items}
        accounts = [account for item in by_iid.values() for account in (item.author, item.assignee) if account]
        pks = self._accounts.store(accounts)
        failures, read_at = {}, {}
        held = HistoryMergeRequest.objects.filter(sync=self._sync, iid__in=by_iid)
        for iid, head_sha, tries, authorship_sha in held.values_list(
            "iid", "head_sha", "authorship_failures", "authorship_sha"
        ):
            failures[iid] = tries if head_sha == by_iid[iid].head_sha else 0
            read_at[iid] = authorship_sha
        rows = HistoryMergeRequest.objects.bulk_create(
            [
                HistoryMergeRequest(
                    sync=self._sync,
                    iid=item.iid,
                    author_id=pks[item.author.uid] if item.author else None,
                    assignee_id=pks[item.assignee.uid] if item.assignee else None,
                    authorship_failures=failures.get(item.iid, 0),
                    **{field: self._clipped(field, getattr(item, field)) for field in self.ITEM_FIELDS},
                )
                for item in by_iid.values()
            ],
            update_conflicts=True,
            unique_fields=["sync", "iid"],
            update_fields=[*self.ITEM_FIELDS, "author", "assignee", "authorship_failures"],
        )
        for row in rows:
            authorship = by_iid[row.iid].authorship
            if authorship and row.updated_at >= self._daiv_start and read_at.get(row.iid, "") != row.head_sha:
                self.save_authorship(row, authorship)

    @staticmethod
    def _clipped(field: str, value: Any) -> Any:
        max_length = HistoryMergeRequest._meta.get_field(field).max_length  # ty: ignore[missing-union-attribute]
        return value[:max_length] if max_length and value else value

    @transaction.atomic
    def save_authorship(self, row: HistoryMergeRequest, authorship: Authorship) -> None:
        """Replace who committed to ``row``, read at its ``head_sha``."""
        people = self._removed.recognize(authorship.authors, self._accounts)
        accounts = {
            (author.name, author.email): author.account
            or HistoryAccount(
                uid=PlatformAccount.author_uid(author.name, author.email),
                username="",
                name=author.name,
                email=author.email,
                is_bot=False,
            )
            for author in authorship.authors
            if not author.is_daiv and (author.name, author.email) not in people
        }
        pks = self._accounts.store(accounts.values())
        commits: defaultdict[tuple[str, str, int | None, bool], list[CommitAuthor]] = defaultdict(list)
        for author in authorship.authors:
            if author.is_daiv:
                key = author.name, self._removed.without_address(author.email), None, True
            elif person := people.get((author.name, author.email)):
                key = "", person.removed_marker, person.pk, False
            else:
                key = author.name, author.email, pks[accounts[author.name, author.email].uid], False
            commits[key].append(author)
        kept = self._removed.kept_answers(row)
        row.authorship.all().delete()  # ty: ignore[missing-attribute]
        row.daiv_commits.all().delete()  # ty: ignore[missing-attribute]
        rows = []
        for (name, email, account, is_daiv), authors in commits.items():
            held = MergeRequestAuthorship(
                merge_request=row,
                name=name,
                email=email,
                account_id=account,
                is_daiv=is_daiv,
                commits=sum(author.commits for author in authors),
                merge_commits=sum(author.merge_commits for author in authors),
            )
            if not is_daiv:
                answer = kept.get((name, email))
                held.counts_as_person = self._removed.settled(authors, held) if answer is None else answer
            rows.append(held)
        MergeRequestAuthorship.objects.bulk_create(rows)
        DaivCommit.objects.bulk_create(
            DaivCommit(merge_request=row, sha=commit.sha, authored_at=commit.authored_at)
            for commit in authorship.daiv_commits
        )
        HistoryMergeRequest.objects.filter(pk=row.pk).update(authorship_sha=row.head_sha)


class BotListing:
    """Goes on listing the bot user's merge requests: tracks their repositories and keeps DAIV's start."""

    def __init__(self, platform: PlatformCalls, state: MergeHistoryState) -> None:
        self._platform = platform
        self._state = state

    def go_on(self) -> None:
        state = self._state
        began = timezone.now()
        if state.listed_since is None or (state.listed_at and began - state.listed_since >= FULL_LISTING_EVERY):
            state.listed_since, state.listed_at, state.listed_through = began, None, None
        pages = self._platform.client.iter_bot_merge_requests(opened_since=state.listed_through)
        while (page := self._platform.call(next, pages, None)) is not None:
            self._save(page)
        if state.listed_at is None:
            state.listed_at, state.ever_listed = timezone.now(), True
            state.save()

    @transaction.atomic
    def _save(self, page: list[tuple[str, datetime]]) -> None:
        state = self._state
        for repo_id in sorted({repo_id for repo_id, _opened_at in page}):
            MergeHistorySync.objects.track(repo_id)
        if page:
            opened = [opened_at for _repo_id, opened_at in page]
            state.listed_through = max(opened)
            if state.daiv_start is None or min(opened) < state.daiv_start:
                state.daiv_start = min(opened)
                self._fetch_again()
        state.save()

    def _fetch_again(self) -> None:
        MergeHistorySync.objects.on_platform().update(
            history_since=self._state.history_since,
            updated_through=None,
            resume="",
            backfilled_at=None,
            due_at=timezone.now(),
        )


class CommitReads:
    """Reads the commits the platform's list doesn't hold, one merge request at a time."""

    def __init__(self, platform: PlatformCalls) -> None:
        self._platform = platform
        self._has_read = False

    def read(self, repo_id: str, row: HistoryMergeRequest) -> Authorship:
        """Who committed to ``row``.

        Raises:
            TurnOver: no time is left. The turn's first read then counts as a failed try: with a whole turn to itself,
                it can't be read at all.
        """
        self._platform.deadline.check()
        is_first, self._has_read = not self._has_read, True
        method = self._platform.client.get_merge_request_authorship
        try:
            return self._platform.call(method, repo_id, row.iid, deadline=self._platform.deadline)
        except TurnOver:
            if is_first:
                self.count_failure(row)
            raise

    @staticmethod
    def count_failure(row: HistoryMergeRequest) -> None:
        HistoryMergeRequest.objects.filter(pk=row.pk).update(authorship_failures=F("authorship_failures") + 1)


class RepositoryFetch:
    """Fetches what changed in one repository, from its saved position."""

    def __init__(
        self,
        sync: MergeHistorySync,
        platform: PlatformCalls,
        accounts: AccountStore,
        commits: CommitReads,
        removed: RemovedPeople,
        state: MergeHistoryState,
    ) -> None:
        self._sync = sync
        self._due_pk = sync.pk
        self._platform = platform
        self._accounts = accounts
        self._commits = commits
        self._removed = removed
        self._daiv_start: datetime = state.daiv_start  # ty: ignore[invalid-assignment]
        self._history_since = state.history_since
        self._failed_commits: set[int] = set()

    def run(self) -> None:
        """Raises one of ``TURN_ENDS`` when the turn has to end; every other failure is this repository's alone."""
        try:
            self._identify()
            if self._read_removed_people():
                self._walk()
        except TURN_ENDS:
            raise
        except RepositoryRefusedError:
            self._refuse()
        except Exception as err:
            self._fail(err)

    def _identify(self) -> None:
        """Read the repository's ID, path and default branch, and settle which row holds its history."""
        repository = self._read_repository()
        with transaction.atomic():
            self._settle(repository.pk, repository.slug)
            self._sync.count_branches(repository.default_branch)
            if self._sync.unreachable_since and self._sync.updated_through is None:
                # Its history was deleted, so it is fetched from the start and is incomplete until then.
                self._sync.backfilled_at = None
            self._sync.unreachable_since = None
            self._sync.history_since = self._sync.history_since or self._history_since
            self._sync.save()

    def _read_repository(self) -> Repository:
        """
        Raises:
            PlatformOutError: the platform fails for the repository.
            RepositoryRefusedError: the platform refuses the repository, or hides its code.
        """
        try:
            return self._platform.call(self._platform.client.get_repository, self._platform_ref)
        except TURN_ENDS:
            raise
        except PLATFORM_ERRORS as err:
            if is_refused(err):
                raise RepositoryRefusedError from err
            self._postpone()
            raise PlatformOutError from err
        except RepositoryCodeHiddenError as err:
            raise RepositoryRefusedError from err

    @property
    def _platform_ref(self) -> str:
        """The numeric ID once known: another project can take a path that a rename freed."""
        return str(self._sync.platform_id or self._sync.repo_id)

    def _settle(self, platform_id: int, path: str) -> None:
        others = MergeHistorySync.objects.filter(provider=self._sync.provider).exclude(pk=self._sync.pk)
        if self._sync.platform_id is None:
            if known := others.filter(platform_id=platform_id).first():
                tracked, self._sync = self._sync, known
                tracked.delete()
                others = others.exclude(pk=known.pk)
                if tracked.repo_id != path:
                    known.remember(tracked.repo_id)
            self._sync.platform_id = platform_id
        if self._sync.repo_id == path:
            return
        if holder := others.filter(repo_id=path).first():
            if holder.platform_id is None:
                holder.delete()
            else:
                holder.move_to(f"{MergeHistorySync.PLACEHOLDER_PREFIX}{holder.platform_id}")
                holder.due_at = timezone.now()
                holder.save()
        self._sync.move_to(path)

    def _read_removed_people(self) -> bool:
        """Whether every removed person can be recognized. If not, this repository isn't fetched now, since something
        of theirs could be stored again."""
        try:
            self._removed.read(self._platform)
        except TURN_ENDS:
            raise
        except Exception as err:
            self._blame(err)
            message = (
                "Merge history: failed to read the account of a removed person, so %s waits; trying again in ten"
                " minutes"
            )
            if is_refused(err):
                # A lasting refusal stops every fetch, so it isn't the outage ``log_failure`` takes a 403 for.
                logger.error(message + " (the platform refuses the account)", self._sync.repo_id)  # noqa: G003
            else:
                log_failure(err, message, self._sync.repo_id)
            return False
        return True

    def _walk(self) -> None:
        sync = self._sync
        since: datetime = sync.updated_through - UPDATE_OVERLAP if sync.updated_through else sync.history_since  # ty: ignore[invalid-assignment]
        pages = self._platform.client.iter_merge_request_history(sync.repo_id, updated_since=since, resume=sync.resume)
        ended = False
        while not ended:
            self._read_accounts()
            self._read_commits()
            page = self._platform.call(next, pages)
            self._save_page(page)
            ended = not page.resume
        self._read_accounts()
        self._read_commits()
        retry = self._missing_commits().exists()
        self._sync.due_at = timezone.now() + RETRY_AFTER if retry else self._next_upkeep()
        self._sync.save(update_fields=["due_at"])

    @staticmethod
    def _next_upkeep() -> datetime:
        """In six hours, or when the next week starts if that is sooner."""
        now = timezone.now()
        return min(now + UPKEEP_EVERY, MergeHistoryState.week_start(now, weeks=1))

    @property
    def _rows(self) -> HistoryRows:
        return HistoryRows(self._sync, self._accounts, self._removed, self._daiv_start)

    @transaction.atomic
    def _save_page(self, page: HistoryPage) -> None:
        sync = self._sync
        self._rows.save(page.items)
        sync.resume = page.resume
        if page.updated_through:
            sync.updated_through = max(page.updated_through, sync.updated_through or page.updated_through)
        if not page.resume:
            sync.synced_at = page.as_of
            sync.backfilled_at = sync.backfilled_at or timezone.now()
        sync.save(update_fields=["resume", "updated_through", "synced_at", "backfilled_at"])

    def _read_accounts(self) -> None:
        for row in self._accounts.unread():
            try:
                account = self._platform.call(self._platform.client.get_platform_account, row.uid)
            except TURN_ENDS:
                raise
            except Exception as err:
                if not is_refused(err):
                    self._blame(err)
                    self._accounts.give_up_on(row)
                    log_failure(
                        err, "Merge history: failed to read platform account %s, trying again in the next turn", row.pk
                    )
                    continue
                account = None
            with transaction.atomic():
                self._accounts.store([account or HistoryAccount(uid=row.uid, username=row.username, is_bot=False)])
                if account is not None:
                    self._removed.take_in(account, self._accounts)

    def _missing_commits(self):
        return HistoryMergeRequest.objects.filter(sync=self._sync).missing_commits(self._daiv_start)

    def _read_commits(self) -> None:
        missing = self._missing_commits().order_by("authorship_failures", "iid")
        while batch := list(missing.exclude(pk__in=self._failed_commits)[:COMMITS_BATCH]):
            for row in batch:
                try:
                    self._rows.save_authorship(row, self._commits.read(self._sync.repo_id, row))
                except TURN_ENDS:
                    raise
                except Exception as err:
                    self._blame(err)
                    self._commits.count_failure(row)
                    self._failed_commits.add(row.pk)
                    log_failure(err, "Merge history: failed to read the commits of %s!%d", self._sync.repo_id, row.iid)

    def _blame(self, err: Exception) -> None:
        """Return when ``err`` is about what was asked for, not about the platform or the whole repository.

        Raises:
            PlatformOutError: the platform fails for the repository as well.
            RepositoryRefusedError: the platform refuses the repository.
        """
        # The failure may have rolled back a removed person's new code or account.
        self._removed.load()
        self._postpone()
        if not isinstance(err, PLATFORM_ERRORS):
            return
        self._read_repository()

    def _postpone(self) -> None:
        """Let the other repositories go first; stored at once, since the turn may end before the failure is told."""
        self._sync.due_at = timezone.now() + RETRY_AFTER
        MergeHistorySync.objects.filter(pk__in=[self._due_pk, self._sync.pk]).update(due_at=self._sync.due_at)

    def _fail(self, err: Exception) -> None:
        if not is_transient_platform_error(err):
            self._sync.resume = ""
            self._sync.save(update_fields=["resume"])
        try:
            self._blame(err)
        except RepositoryRefusedError:
            self._refuse()
            return
        log_failure(err, "Merge history: failed to fetch %s, trying again in ten minutes", self._sync.repo_id)

    def _refuse(self) -> None:
        """Mark a repository the platform answers 403 or 404 for, and delete its history once that has lasted."""
        sync = self._sync
        if sync.platform_id is None and (
            MergeHistorySync.objects
            .filter(provider=sync.provider, former_repo_ids__contains=[sync.repo_id])
            .exclude(pk=sync.pk)
            .exists()
        ):
            sync.delete()
            return
        if sync.unreachable_since is None:
            logger.warning("Merge history: the platform refuses %s; keeping what is held", sync.repo_id)
            sync.unreachable_since = timezone.now()
        elif timezone.now() - sync.unreachable_since >= KEPT_WHEN_REFUSED:
            self._delete_history()
        sync.due_at = timezone.now() + UPKEEP_EVERY
        sync.save(update_fields=["unreachable_since", "due_at"])

    @transaction.atomic
    def _delete_history(self) -> None:
        """Forget the merge requests. ``backfilled_at`` is cleared only where DAIV worked: the Impact view takes a
        repository without one for one DAIV worked in, and would count another as unreachable from now on."""
        sync = self._sync
        held = HistoryMergeRequest.objects.filter(sync=sync)
        if not (sync.updated_through or sync.resume or held.exists()):
            return
        by_daiv = Q(author__is_bot_user=True) | Exists(DaivCommit.objects.filter(merge_request=OuterRef("pk")))
        if held.filter(by_daiv).exists():
            sync.backfilled_at = None
        held.delete()
        sync.updated_through, sync.resume = None, ""
        sync.save(update_fields=["updated_through", "resume", "backfilled_at"])
        logger.warning(
            "Merge history: deleted what was held of %s, which the platform has refused for %d days",
            sync.repo_id,
            KEPT_WHEN_REFUSED.days,
        )


class MergeHistoryTurn:
    """One turn of the sync. The next one goes on where it ended."""

    def __init__(self, deadline: Deadline | None = None) -> None:
        self._deadline = deadline or Deadline(TURN_SECONDS)

    def run(self) -> None:
        if not AddressCodes.are_current():
            logger.error(
                "Merge history: nothing is fetched, because the encryption key changed and DAIV can't recognize the"
                " people who were removed. Restore the key, or run django-admin remove_person --accept-new-key"
            )
            return
        platform = None
        try:
            platform = PlatformCalls(RepoClient.create_no_wait_instance(), self._deadline)
            self._work(platform)
        except TurnOver:
            pass
        except PlatformRateLimitedError as err:
            logger.info("Merge history: the turn ends at a rate limit: %s", err)
        except PlatformOutError as err:
            log_failure(err.__cause__ or err, "Merge history: the git platform is out, trying again in the next turn")
        except PLATFORM_ERRORS as err:
            log_failure(err, "Merge history: could not reach the git platform")
        except Exception as err:
            # Raised further, Sentry would send its frames and the names in them. The next turn goes on from there.
            log_failure(err, "Merge history: the turn failed, trying again in the next one")
        finally:
            if platform is not None and platform.reached_at is not None:
                MergeHistoryState.objects.filter(pk=MergeHistoryState.SINGLETON_PK).update(
                    reached_at=platform.reached_at
                )

    def _work(self, platform: PlatformCalls) -> None:
        state = MergeHistoryState.load()
        bot = platform.call(lambda: platform.client.bot_identity)
        try:
            BotListing(platform, state).go_on()
        except TURN_ENDS:
            raise
        except PLATFORM_ERRORS as err:
            # The repositories have endpoints of their own, and the listing goes on where it stopped.
            log_failure(err, "Merge history: failed to list the bot user's merge requests")
        if state.daiv_start is None:
            return
        accounts = AccountStore(platform.client.git_platform.value, bot.uid)
        commits = CommitReads(platform)
        removed = RemovedPeople()
        while sync := self._next_due():
            RepositoryFetch(sync, platform, accounts, commits, removed, state).run()
        accounts.delete_left_over()

    @staticmethod
    def _next_due() -> MergeHistorySync | None:
        due = MergeHistorySync.objects.on_platform().filter(due_at__lte=timezone.now())
        return due.order_by("due_at", "pk").first()
