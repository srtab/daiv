"""Whether delivery changed since DAIV started: what the **Impact** view of Insights shows.

``ImpactReport`` is the page's only reader of the merge history. It calculates on each request, in a number of queries
that doesn't grow with repositories, accounts or merges, and gives counts and dates, never a name or an account ID.

Weeks run from Monday in the instance's time zone. The figure is a period's merges divided by the sum of each week's
active developers.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from functools import cached_property
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, Self

from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.db.models.functions import TruncWeek
from django.utils import timezone
from django.utils.formats import date_format, number_format

from sessions.models import PublishStatus, Run

from accounts.models import Kind
from codebase.conf import settings as codebase_settings
from codebase.models import (
    HISTORY_WEEKS_BEFORE_START,
    DaivCommit,
    HistoryMergeRequest,
    MergeHistoryState,
    MergeHistorySync,
    PlatformAccount,
    RepositoryCatalog,
)

if TYPE_CHECKING:
    from collections.abc import Hashable, Iterable, Iterator

    from django.db.models import QuerySet

PERIOD_WEEKS = 12
MIN_BASELINE_WEEKS = 12
FEW_DEVELOPERS = 5
OUTAGE_AFTER = timedelta(hours=1)
WAIT_FOR_NEW_WEEK = timedelta(hours=24)

TENTH = Decimal("0.1")
PUBLISHED = (PublishStatus.OPENED, PublishStatus.PUSHED)


@dataclass(frozen=True)
class Weeks:
    """Full weeks, from the Monday ``start`` to the Monday ``end``, which is the first day after them."""

    start: datetime
    end: datetime

    @property
    def count(self) -> int:
        return (timezone.localdate(self.end) - timezone.localdate(self.start)).days // 7

    @property
    def mondays(self) -> list[date]:
        first = timezone.localdate(self.start)
        return [first + timedelta(weeks=week) for week in range(self.count)]

    @property
    def dates(self) -> str:
        first, last = timezone.localdate(self.start), timezone.localdate(self.end) - timedelta(days=1)
        first_format = "MONTH_DAY_FORMAT" if first.year == last.year else "DATE_FORMAT"
        return f"{date_format(first, first_format)} – {date_format(last, 'DATE_FORMAT')}"


@dataclass(frozen=True)
class Periods:
    """The weeks the figures are about.

    Attributes:
        current: The latest 12 full weeks DAIV holds.
        baseline: The weeks before the one DAIV started in, a year at most; none when the history begins later.
        daiv_start: When DAIV opened its first merge request.
        first_full_week: The first Monday on or after ``daiv_start``.
        last_fetch: When the platform last answered, once that is over an hour ago; empty while it answers.
    """

    current: Weeks
    baseline: Weeks | None = None
    daiv_start: datetime | None = None
    first_full_week: datetime | None = None
    last_fetch: datetime | None = None

    @property
    def is_new(self) -> bool:
        """Whether the current period begins before DAIV's first full week."""
        return self.first_full_week is not None and self.current.start < self.first_full_week

    @property
    def weeks_since_start(self) -> int:
        return max(0, Weeks(self.first_full_week, self.current.end).count) if self.first_full_week else 0

    @property
    def compares_from(self) -> date | None:
        return self.first_full_week and timezone.localdate(self.first_full_week) + timedelta(weeks=PERIOD_WEEKS)

    @property
    def has_baseline(self) -> bool:
        return self.baseline is not None and self.baseline.count >= MIN_BASELINE_WEEKS

    @property
    def is_full_year(self) -> bool:
        return self.baseline is not None and self.baseline.count == HISTORY_WEEKS_BEFORE_START


@dataclass(frozen=True)
class Coverage:
    """What the figures cover and what they leave out."""

    covered: int
    incomplete: int
    unreachable: int
    never_worked_in: int
    automated_accounts: int
    unreadable: int
    """The merges of the current period whose commits DAIV gave up reading, among those delivery counts."""

    @property
    def worked_in(self) -> int:
        return self.covered + self.incomplete + self.unreachable


@dataclass(frozen=True)
class PeriodDelivery:
    """What was merged in some weeks. ``developer_weeks`` is the sum of each week's active developers."""

    weeks: int
    merges: int
    with_daiv: int
    unreadable: int
    developer_weeks: int

    def _per_developer(self, merges: int) -> Decimal:
        if not self.developer_weeks:
            return Decimal("0.0")
        return self._rounded(Decimal(merges) / self.developer_weeks, TENTH)

    @staticmethod
    def _rounded(value: Decimal, step: Decimal) -> Decimal:
        return value.quantize(step, rounding=ROUND_HALF_UP)

    @property
    def figure(self) -> Decimal:
        return self._per_developer(self.merges)

    @property
    def figure_with_daiv(self) -> Decimal:
        return self._per_developer(self.with_daiv)

    @property
    def figure_without_daiv(self) -> Decimal:
        """From the rounded figures, so that the two parts a reader adds up give the total."""
        return self.figure - self.figure_with_daiv

    @property
    def developers(self) -> Decimal:
        """The average number of developers active a week, with one decimal below 10."""
        average = Decimal(self.developer_weeks) / self.weeks
        tenths = self._rounded(average, TENTH)
        return tenths if tenths < 10 else self._rounded(average, Decimal(1))

    @property
    def is_small(self) -> bool:
        return self.developers < FEW_DEVELOPERS


class DeliveryState(StrEnum):
    """What the delivery part can show, and why not more."""

    COMPARED = "compared"
    NEW = "new"
    NEW_WITHOUT_HISTORY = "new_without_history"
    NO_HISTORY = "no_history"
    NOBODY_BEFORE = "nobody_before"
    NOBODY_NOW = "nobody_now"


@dataclass(frozen=True)
class TrendColumn:
    """One column of the chart. Heights are in percent of the plot's."""

    dates: str
    delivery: PeriodDelivery
    height_with: float
    height_without: float
    opens_right: bool
    """Whether its card opens to its right, away from the chart's nearer end."""


@dataclass(frozen=True)
class Trend:
    """The chart. Positions and heights are in percent of the plot, from its left and its bottom."""

    columns: list[TrendColumn]
    weeks_per_column: int
    start_at: float
    current_from: float
    current_height: float
    baseline_until: float
    baseline_height: float | None
    """Empty without a baseline to compare with."""


@dataclass(frozen=True)
class Delivery:
    state: DeliveryState
    now: PeriodDelivery | None = None
    before: PeriodDelivery | None = None
    """Only when the two are compared."""
    trend: Trend | None = None

    @property
    def has_few_developers(self) -> bool:
        return any(period.is_small for period in (self.now, self.before) if period is not None)

    @property
    def change_with_daiv(self) -> str:
        return self._signed(self.now.figure_with_daiv - self.before.figure_with_daiv)  # ty: ignore[missing-union-attribute]

    @property
    def change_without_daiv(self) -> str:
        return self._signed(self.now.figure_without_daiv - self.before.figure_without_daiv)  # ty: ignore[missing-union-attribute]

    @staticmethod
    def _signed(change: Decimal) -> str:
        sign = "+" if change > 0 else "\u2212" if change < 0 else ""
        return f"{sign}{number_format(abs(change))}"


@dataclass
class _Week:
    merges: int = 0
    with_daiv: int = 0
    unreadable: int = 0
    developers: set[Hashable] = field(default_factory=set)


class WeeklyMerges:
    """The merges and active developers of each week, by its Monday."""

    def __init__(self) -> None:
        self._weeks: defaultdict[date, _Week] = defaultdict(_Week)

    def add(self, monday: date, developer: Hashable | None, *, merges: int, with_daiv: int, unreadable: int) -> None:
        week = self._weeks[monday]
        week.merges += merges
        week.with_daiv += with_daiv
        week.unreadable += unreadable
        if developer is not None:
            week.developers.add(developer)

    def over(self, weeks: Weeks) -> PeriodDelivery:
        held = [self._weeks[monday] for monday in weeks.mondays if monday in self._weeks]
        return PeriodDelivery(
            weeks=weeks.count,
            merges=sum(week.merges for week in held),
            with_daiv=sum(week.with_daiv for week in held),
            unreadable=sum(week.unreadable for week in held),
            developer_weeks=sum(len(week.developers) for week in held),
        )


class TrendChart:
    """Lays the chart out over ``weeks``. Its columns count back from the end, so only the first can be shorter."""

    COLUMN_WEEKS: ClassVar[int] = 4
    LONG_COLUMN_WEEKS: ClassVar[int] = 12
    MAX_COLUMNS: ClassVar[int] = 40
    HEADROOM: ClassVar[float] = 1.12

    def __init__(self, weeks: Weeks, merges: WeeklyMerges) -> None:
        self._weeks = weeks
        self._merges = merges

    @cached_property
    def _weeks_per_column(self) -> int:
        fits = self._weeks.count <= self.COLUMN_WEEKS * self.MAX_COLUMNS
        return self.COLUMN_WEEKS if fits else self.LONG_COLUMN_WEEKS

    @cached_property
    def _spans(self) -> list[Weeks]:
        spans = []
        for weeks_back in range(0, self._weeks.count, self._weeks_per_column):
            end = MergeHistoryState.week_start(self._weeks.end, weeks=-weeks_back)
            start = MergeHistoryState.week_start(end, weeks=-self._weeks_per_column)
            spans.append(Weeks(max(start, self._weeks.start), end))
        return spans[::-1]

    def _position(self, moment: datetime) -> float:
        for index, span in enumerate(self._spans):
            if moment < span.end:
                share = (moment - span.start) / (span.end - span.start)
                return round((index + share) / len(self._spans) * 100, 2)
        return 100.0

    def draw(self, periods: Periods, now: PeriodDelivery, before: PeriodDelivery | None) -> Trend:
        held = [self._merges.over(span) for span in self._spans]
        highest = float(max(delivery.figure for delivery in (*held, now, *([before] if before else []))))
        scale = highest * self.HEADROOM or 1

        def height(figure: Decimal) -> float:
            return round(float(figure) / scale * 100, 2)

        return Trend(
            columns=[
                TrendColumn(
                    dates=span.dates,
                    delivery=delivery,
                    height_with=height(delivery.figure_with_daiv),
                    height_without=height(delivery.figure_without_daiv),
                    opens_right=index < len(held) / 2,
                )
                for index, (span, delivery) in enumerate(zip(self._spans, held, strict=True))
            ],
            weeks_per_column=self._weeks_per_column,
            start_at=self._position(periods.daiv_start),  # ty: ignore[invalid-argument-type]
            current_from=self._position(periods.current.start),
            current_height=height(now.figure),
            baseline_until=self._position(periods.baseline.end),  # ty: ignore[missing-union-attribute]
            baseline_height=height(before.figure) if before else None,
        )


class _Repository(NamedTuple):
    pk: int
    repo_id: str
    former_repo_ids: list[str]
    synced_at: datetime | None
    unreachable_since: datetime | None
    is_complete: bool
    first_merge: datetime | None

    @property
    def paths(self) -> list[str]:
        return [self.repo_id, *self.former_repo_ids]


class PlatformAccounts:
    """The platform's accounts, and which are automated as they are corrected now."""

    @cached_property
    def by_pk(self) -> dict[int, PlatformAccount]:
        accounts = PlatformAccount.objects.on_platform().platform_accounts()  # ty: ignore[missing-attribute]
        return accounts.only("uid", "is_bot_user", "detected_reason", "automated_override").in_bulk()

    @property
    def automated_count(self) -> int:
        return sum(account.is_automated for account in self.by_pk.values())

    def is_automated(self, pk: int | None) -> bool:
        return pk in self.by_pk and self.by_pk[pk].is_automated

    @cached_property
    def tool_uids(self) -> set[str]:
        """The accounts that are no person's: automated, or the bot user's."""
        return {account.uid for account in self.by_pk.values() if account.is_automated or account.is_bot_user}


class _PublishingRun(NamedTuple):
    repo_id: str
    merge_request_iid: int | None
    publish_status: str
    pushed_sha: str
    code_changes: bool
    repo_publishes: list[dict[str, Any]]
    merge_requests: list[dict[str, Any]]
    user_id: int | None
    user__kind: str | None
    external_provider: str
    external_uid: str

    @property
    def published(self) -> Iterator[tuple[str | None, int]]:
        """The path and number of each merge request the run published. Older runs, which hold no publish outcome, say
        only that they changed code, and list the ones outside their main repository in ``merge_requests``."""
        changed_code = self.code_changes and not self.publish_status and not self.repo_publishes
        # Only draft recovery leaves a pushed commit on a failed publish, with the merge request it opened.
        recovered_draft = self.publish_status == PublishStatus.FAILED and bool(self.pushed_sha)
        is_main_published = changed_code or recovered_draft or self.publish_status in PUBLISHED
        found = [
            (item.get("repository"), item.get("merge_request_iid"), item.get("status") in PUBLISHED)
            for item in self.repo_publishes
        ]
        found.append((self.repo_id, self.merge_request_iid, is_main_published))
        found += [(item.get("repo_id"), item.get("merge_request_id"), changed_code) for item in self.merge_requests]
        yield from ((path, int(iid)) for path, iid, is_published in found if is_published and iid)


class Developers:
    """Finds the person behind each merge request, one key for a DAIV user and every platform account they linked.

    A service account, an automated account and the bot user are no person.
    """

    def __init__(self, accounts: PlatformAccounts, repositories: Iterable[_Repository]) -> None:
        self._accounts = accounts
        rows = list(repositories)
        former = {path: row.pk for row in rows for path in row.former_repo_ids}
        self._repositories = former | {row.repo_id: row.pk for row in rows}

    def of_account(self, pk: int | None) -> Hashable | None:
        """The person of the platform account ``pk``."""
        account = self._accounts.by_pk.get(pk) if pk is not None else None
        return self._of_uid(account.uid) if account else None

    def who_asked(self, repository: int, iid: int, assignee: int | None) -> Hashable | None:
        """The person whose run first published a merge request of the bot user, else its assignee."""
        return self._publishers.get((repository, iid)) or self.of_account(assignee)

    @cached_property
    def _links(self) -> dict[str, int]:
        """The DAIV user of each linked platform account."""
        from allauth.socialaccount.models import SocialAccount

        links = SocialAccount.objects.filter(provider=codebase_settings.CLIENT.value)
        return dict(links.values_list("uid", "user_id"))

    @cached_property
    def _users_without_a_person(self) -> set[int]:
        """Those who linked only accounts that are no person's."""
        people = {user for uid, user in self._links.items() if uid not in self._accounts.tool_uids}
        return set(self._links.values()) - people

    def _of_uid(self, uid: str) -> Hashable | None:
        if not uid or uid in self._accounts.tool_uids:
            return None
        user = self._links.get(uid)
        return ("account", uid) if user is None else ("user", user)

    def _of_run(self, run: _PublishingRun) -> Hashable | None:
        if run.user_id is not None:
            is_person = run.user__kind != Kind.SERVICE and run.user_id not in self._users_without_a_person
            return ("user", run.user_id) if is_person else None
        return self._of_uid(run.external_uid) if run.external_provider == codebase_settings.CLIENT.value else None

    @cached_property
    def _publishers(self) -> dict[tuple[int, int], Hashable | None]:
        """The person of the earliest run that published each merge request, by repository and number."""
        runs = (
            Run.objects
            .filter(Q(publish_status__in=PUBLISHED) | Q(code_changes=True) | ~Q(repo_publishes=[]))
            .order_by("created_at", "pk")
            .values_list(*_PublishingRun._fields)
        )
        publishers: dict[tuple[int, int], Hashable | None] = {}
        for row in runs.iterator():
            run = _PublishingRun(*row)
            for path, iid in run.published:
                repository = self._repositories.get(path)
                if repository is not None:
                    publishers.setdefault((repository, iid), self._of_run(run))
        return publishers


class ReportState(StrEnum):
    """What the whole block shows. Only ``READY`` has figures."""

    NOT_LISTED = "not_listed"
    NOT_STARTED = "not_started"
    OUT_OF_REACH = "out_of_reach"
    FETCHING = "fetching"
    READY = "ready"


class ImpactReport:
    """The figures of the Impact view, each part read from the database when it is first asked for."""

    def __init__(self, now: datetime | None = None) -> None:
        self._now = now or timezone.now()
        self._accounts = PlatformAccounts()

    def load(self) -> Self:
        """Calculate every part now, so that a failure is raised here and not while the page renders."""
        _ = self.state, self.periods, self.delivery, self.coverage
        return self

    @cached_property
    def _history(self) -> MergeHistoryState:
        return MergeHistoryState.load()

    @cached_property
    def _worked_in(self) -> list[_Repository]:
        """The repositories DAIV worked in, and those whose first fetch hasn't told yet."""
        merge_requests = HistoryMergeRequest.objects.filter(sync=OuterRef("pk")).order_by()
        first_merge = merge_requests.filter(merged_at__isnull=False).order_by("merged_at").values("merged_at")[:1]
        complete = MergeHistorySync.objects.complete().filter(pk=OuterRef("pk"))
        rows = (
            MergeHistorySync.objects
            .on_platform()
            .filter(
                Q(backfilled_at=None)
                | Exists(merge_requests.filter(author__is_bot_user=True))
                | Exists(DaivCommit.objects.filter(merge_request__sync=OuterRef("pk")))
            )
            .annotate(is_complete=Exists(complete), first_merge=Subquery(first_merge))
            .values_list(*_Repository._fields)
        )
        return [_Repository(*row) for row in rows]

    @cached_property
    def _covered(self) -> list[_Repository]:
        end = self._current.end
        return [row for row in self._worked_in if row.is_complete and row.synced_at and row.synced_at >= end]

    @cached_property
    def state(self) -> ReportState:
        if self._history.daiv_start is None:
            return ReportState.NOT_STARTED if self._history.ever_listed else ReportState.NOT_LISTED
        if not self._worked_in:
            return ReportState.NOT_STARTED
        if all(row.unreachable_since for row in self._worked_in):
            return ReportState.OUT_OF_REACH
        return ReportState.READY if self._covered else ReportState.FETCHING

    @cached_property
    def _last_fetch(self) -> datetime | None:
        reached = self._history.reached_at
        return reached if reached is not None and self._now - reached > OUTAGE_AFTER else None

    @cached_property
    def _current(self) -> Weeks:
        """The week that just ended counts once every complete repository was fetched since, or after a day. During an
        outage that day stands still."""
        clock = self._last_fetch or self._now
        end = MergeHistoryState.week_start(clock)
        fetched = all(row.synced_at and row.synced_at >= end for row in self._worked_in if row.is_complete)
        if clock - end < WAIT_FOR_NEW_WEEK and not fetched:
            end = MergeHistoryState.week_start(end, weeks=-1)
        return Weeks(MergeHistoryState.week_start(end, weeks=-PERIOD_WEEKS), end)

    @cached_property
    def periods(self) -> Periods:
        started = self._history.daiv_start
        if started is None:
            return Periods(current=self._current, last_fetch=self._last_fetch)
        return Periods(
            current=self._current,
            last_fetch=self._last_fetch,
            baseline=self._baseline(started),
            daiv_start=started,
            first_full_week=self._monday_from(started),
        )

    @staticmethod
    def _monday_from(moment: datetime) -> datetime:
        """The first Monday at or after ``moment``."""
        monday = MergeHistoryState.week_start(moment)
        return monday if monday == moment else MergeHistoryState.week_start(moment, weeks=1)

    def _baseline(self, started: datetime) -> Weeks:
        end = MergeHistoryState.week_start(started)
        merges = [row.first_merge for row in self._covered if row.first_merge]
        if not merges:
            return Weeks(end, end)
        year_before = MergeHistoryState.week_start(end, weeks=-HISTORY_WEEKS_BEFORE_START)
        first = min(merges)
        # The fetch begins at that Monday, so a first merge later in its week still means a full year is held.
        is_full_year = first < MergeHistoryState.week_start(year_before, weeks=1)
        return Weeks(year_before if is_full_year else min(end, self._monday_from(first)), end)

    @cached_property
    def coverage(self) -> Coverage:
        unreachable = sum(row.unreachable_since is not None for row in self._worked_in)
        covered = len(self._covered)
        paths = {path for row in self._worked_in for path in row.paths}
        catalog = RepositoryCatalog.objects.filter(provider=codebase_settings.CLIENT.value)
        return Coverage(
            covered=covered,
            incomplete=len(self._worked_in) - covered - unreachable,
            unreachable=unreachable,
            never_worked_in=catalog.exclude(slug__in=paths).count(),
            automated_accounts=self._accounts.automated_count,
            unreadable=self.delivery.now.unreadable if self.delivery and self.delivery.now else 0,
        )

    @cached_property
    def delivery(self) -> Delivery | None:
        """Empty while there is nothing to count."""
        periods = self.periods
        if self.state != ReportState.READY or periods.baseline is None:
            return None
        if periods.is_new:
            return Delivery(DeliveryState.NEW if periods.has_baseline else DeliveryState.NEW_WITHOUT_HISTORY)
        shown = Weeks(periods.baseline.start, periods.current.end)
        merges = self._merges(shown)
        now = merges.over(periods.current)
        if not now.developer_weeks:
            return Delivery(DeliveryState.NOBODY_NOW)
        before = merges.over(periods.baseline) if periods.has_baseline else None
        if before is None:
            state = DeliveryState.NO_HISTORY
        elif before.developer_weeks:
            state = DeliveryState.COMPARED
        else:
            state, before = DeliveryState.NOBODY_BEFORE, None
        return Delivery(state, now, before, TrendChart(shown, merges).draw(periods, now, before))

    def _merges(self, weeks: Weeks) -> WeeklyMerges:
        counted = self._counted(weeks)
        developers = Developers(self._accounts, self._worked_in)
        weekly = WeeklyMerges()
        by_people = counted.filter(Q(author=None) | Q(author__is_bot_user=False))
        by_author = by_people.values_list("week", "author").annotate(
            merges=Count("pk"),
            with_code=Count("pk", filter=Q(with_daiv=True)),
            gave_up=Count("pk", filter=Q(unreadable=True)),
        )
        for week, author, merges, with_daiv, unreadable in by_author.order_by():
            if not self._accounts.is_automated(author):
                weekly.add(
                    timezone.localdate(week),
                    developers.of_account(author),
                    merges=merges,
                    with_daiv=with_daiv,
                    unreadable=unreadable,
                )
        by_daiv = counted.filter(author__is_bot_user=True).order_by()
        for week, repository, iid, assignee, with_daiv, unreadable in by_daiv.values_list(
            "week", "sync", "iid", "assignee", "with_daiv", "unreadable"
        ):
            person = developers.who_asked(repository, iid, assignee)
            weekly.add(timezone.localdate(week), person, merges=1, with_daiv=int(with_daiv), unreadable=int(unreadable))
        return weekly

    def _counted(self, weeks: Weeks) -> QuerySet[HistoryMergeRequest]:
        """The merges of the covered repositories into a branch that counts, with the week of each."""
        return (
            HistoryMergeRequest.objects
            .filter(
                sync__in=[row.pk for row in self._covered],
                state=HistoryMergeRequest.State.MERGED,
                merged_at__gte=weeks.start,
                merged_at__lt=weeks.end,
            )
            .into_counted_branch()
            .with_authorship(self._history.daiv_start)  # ty: ignore[invalid-argument-type]
            .annotate(week=TruncWeek("merged_at", tzinfo=timezone.get_current_timezone()))
        )
