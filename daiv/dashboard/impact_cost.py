"""What a merged change cost, for the **Impact** view: the model spend on code of some weeks, and the changes with
DAIV's code merged in them. ``dashboard.impact.ImpactReport`` puts the two together.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from enum import StrEnum
from functools import cached_property
from typing import TYPE_CHECKING, NamedTuple

from django.db.models import Count, F, Max, Q, Sum
from django.utils import timezone
from django.utils.formats import number_format
from django.utils.translation import gettext as _

from sessions.managers import RUN_SPEND
from sessions.models import SpendRecord

from codebase.models import DaivCommit, HistoryMergeRequest, MergeHistoryState

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping
    from datetime import date, datetime

    from dashboard.impact import Weeks

PERIOD_WEEKS = 12
CENT = Decimal("0.01")
WHOLE_DOLLARS_FROM = 10

WORKED_ON_CODE = (
    RUN_SPEND
    & Q(run__isnull=False)
    & (Q(run__code_changes=True) | ~Q(run__publish_status="") | ~Q(run__repo_publishes=[]) | Q(run__edited_files=True))
)


class Bound(StrEnum):
    """Which way an amount can be wrong."""

    NONE = ""
    AT_LEAST = "at_least"
    UP_TO = "up_to"

    @property
    def rounding(self) -> str:
        """How to round an amount so that "at least" never shows more than it, and "up to" never less."""
        return {Bound.AT_LEAST: ROUND_FLOOR, Bound.UP_TO: ROUND_CEILING}.get(self, ROUND_HALF_UP)


@dataclass(frozen=True)
class Amount:
    """US dollars as the page writes them. ``is_rate`` keeps the cents of a cost per change."""

    dollars: Decimal
    bound: Bound = Bound.NONE
    is_rate: bool = False

    @property
    def shown(self) -> Decimal:
        """The dollars a reader can tell apart: in whole cents, and none under a cent."""
        return Decimal(0) if self.dollars < CENT else self.dollars.quantize(CENT, rounding=self.bound.rounding)

    @property
    def figure(self) -> str:
        """The amount without its bound."""
        if not self.dollars or (self.dollars < CENT and self.bound == Bound.AT_LEAST):
            return "$0"
        if self.dollars < CENT:
            cent = self._written(CENT, 2)
            return cent if self.bound == Bound.UP_TO else _("under %(amount)s") % {"amount": cent}
        cents = self.shown
        if self.is_rate or cents < WHOLE_DOLLARS_FROM:
            return self._written(cents, 2)
        return self._written(cents.quantize(Decimal(1), rounding=self.bound.rounding), 0)

    @staticmethod
    def _written(dollars: Decimal, places: int) -> str:
        return f"${number_format(dollars, places)}"

    def __str__(self) -> str:
        if self.bound == Bound.AT_LEAST:
            return _("at least %(amount)s") % {"amount": self.figure}
        if self.bound == Bound.UP_TO:
            return _("up to %(amount)s") % {"amount": self.figure}
        return self.figure


@dataclass(frozen=True)
class SpendSum:
    """The model spend of some records. ``unpriced_models`` had tokens without a price."""

    records: int = 0
    cost: Decimal = Decimal(0)
    reported_records: int = 0
    tokens: int = 0
    unpriced_tokens: int = 0
    unpriced_models: frozenset[str] = frozenset()

    def __add__(self, other: SpendSum) -> SpendSum:
        return SpendSum(
            records=self.records + other.records,
            cost=self.cost + other.cost,
            reported_records=self.reported_records + other.reported_records,
            tokens=self.tokens + other.tokens,
            unpriced_tokens=self.unpriced_tokens + other.unpriced_tokens,
            unpriced_models=self.unpriced_models | other.unpriced_models,
        )

    @property
    def is_spend(self) -> bool:
        return self.cost > 0 or self.unpriced_tokens > 0

    @property
    def has_no_price(self) -> bool:
        """Whether there are tokens and none of them has a price."""
        is_priced = self.cost or self.reported_records or self.unpriced_tokens < self.tokens
        return self.unpriced_tokens > 0 and not is_priced


@dataclass(frozen=True)
class MergedChanges:
    """How many changes with DAIV's code were merged, by who opened them. Automated accounts count as people."""

    by_daiv: int = 0
    by_people: int = 0

    def __add__(self, other: MergedChanges) -> MergedChanges:
        return MergedChanges(self.by_daiv + other.by_daiv, self.by_people + other.by_people)

    @property
    def total(self) -> int:
        return self.by_daiv + self.by_people


class CostState(StrEnum):
    """What the cost part shows."""

    NO_PRICE = "no_price"
    NO_PRICE_FOR_CODE = "no_price_for_code"
    PER_CHANGE = "per_change"
    NOTHING_MERGED = "nothing_merged"
    NO_SPEND = "no_spend"
    NO_WORK = "no_work"


@dataclass(frozen=True)
class Cost:
    """What the merged changes of the current period cost, everywhere or in one repository, which has no ``other``.

    Attributes:
        code: The spend of runs that worked on code.
        other: The rest: other runs, and calls outside a run.
        changes: The merges that brought in code of DAIV's that no earlier merge had.
        merges_in_delivery: The merges with DAIV's code that delivery counts; empty when it shows no figure.
        attempts_recorded_from: The Monday from which every run records its edits; empty when all of the period do.
        attempts_recorded_later: Whether that Monday is still to come.
    """

    code: SpendSum
    other: SpendSum
    changes: MergedChanges
    merges_in_delivery: int | None = None
    attempts_recorded_from: date | None = None
    attempts_recorded_later: bool = False

    @property
    def state(self) -> CostState:
        if (self.code + self.other).has_no_price:
            return CostState.NO_PRICE
        if self.code.has_no_price:
            return CostState.NO_PRICE_FOR_CODE
        if self.code.is_spend and self.changes.total:
            return CostState.PER_CHANGE
        if self.code.records and not self.changes.total:
            return CostState.NOTHING_MERGED
        return CostState.NO_SPEND if self.changes.total else CostState.NO_WORK

    @property
    def attempts_incomplete(self) -> bool:
        return self.attempts_recorded_from is not None

    @property
    def attempts_complete_from(self) -> date | None:
        """When the current period no longer holds a week from before the recording."""
        return self.attempts_recorded_from and self.attempts_recorded_from + timedelta(weeks=PERIOD_WEEKS)

    @property
    def shows_spend_on_code(self) -> bool:
        return self.state in (CostState.PER_CHANGE, CostState.NOTHING_MERGED)

    @property
    def unpriced_models(self) -> list[str]:
        """Those the box or the note names: a box for the models of code leaves the note those of the other spend."""
        spend = self.other if self.state == CostState.NO_PRICE_FOR_CODE else self.code + self.other
        return sorted(spend.unpriced_models)

    @property
    def unpriced_code_models(self) -> list[str]:
        return sorted(self.code.unpriced_models)

    @property
    def _code_bound(self) -> Bound:
        return Bound.AT_LEAST if self.unpriced_models or self.attempts_incomplete else Bound.NONE

    @property
    def per_change(self) -> Amount:
        return Amount(self.code.cost / self.changes.total, self._code_bound, is_rate=True)

    @property
    def on_code(self) -> Amount:
        return Amount(self.code.cost, self._code_bound)

    @property
    def on_other(self) -> Amount:
        """It can hold failed attempts and miss tokens without a price at once, and then has no bound."""
        if self.unpriced_models:
            return Amount(self.other.cost, Bound.NONE if self.attempts_incomplete else Bound.AT_LEAST)
        return Amount(self.other.cost, Bound.UP_TO if self.attempts_incomplete else Bound.NONE)

    @property
    def explains_delivery_count(self) -> bool:
        """Whether delivery shows another number of merges with DAIV's code beside this one."""
        if self.state in (CostState.NO_PRICE, CostState.NO_PRICE_FOR_CODE):
            return False
        return self.merges_in_delivery is not None and self.merges_in_delivery != self.changes.total


class PeriodSpend:
    """The model spend of ``weeks``. ``repositories`` holds the repository of each path DAIV worked under, and
    ``covered`` those the figures cover."""

    def __init__(self, weeks: Weeks, repositories: Mapping[str, int], covered: Collection[int]) -> None:
        self._weeks = weeks
        self._repositories = repositories
        self._covered = covered

    @cached_property
    def on_code_and_other(self) -> tuple[dict[int | None, SpendSum], SpendSum]:
        """The spend on code by repository, and all the rest. Spend on code in a repository DAIV worked in that isn't
        covered is in neither. In those DAIV never worked in, held together under None, it is on attempts that failed.
        """
        rows = (
            SpendRecord.objects
            .in_window(self._weeks)
            .annotate(on_code=WORKED_ON_CODE)
            .values_list("on_code", "repo_id", "model", "provider_slug")
            .annotate(
                records=Count("pk"),
                cost=Sum("cost_usd"),
                reported=Count("pk", filter=Q(cost_reported=True)),
                tokens=Sum("total_tokens"),
                unpriced=Sum("unpriced_tokens"),
            )
            .order_by()
        )
        code: defaultdict[int | None, SpendSum] = defaultdict(SpendSum)
        other = SpendSum()
        for on_code, path, model, _provider, records, cost, reported, tokens, unpriced in rows:
            spend = SpendSum(records, cost, reported, tokens, unpriced, frozenset([model] if unpriced else []))
            repository = self._repositories.get(path)
            if not on_code:
                other += spend
            elif repository is None or repository in self._covered:
                code[repository] += spend
        return dict(code), other

    @cached_property
    def unrecorded_attempts(self) -> tuple[date | None, set[int | None]]:
        """The Monday after the last run with spend that holds no record of edits, wherever it ran, and the
        repositories where the period has such runs; empty when it has none."""
        unrecorded = SpendRecord.objects.filter(
            RUN_SPEND, run__isnull=False, run__edited_files=None, occurred_at__gte=self._weeks.start
        )
        by_path = (
            unrecorded
            .order_by()
            .values_list("repo_id")
            .annotate(last=Max("occurred_at"), in_period=Count("pk", filter=Q(occurred_at__lt=self._weeks.end)))
        )
        found = list(by_path)
        incomplete = {self._repositories.get(path) for path, _last, in_period in found if in_period}
        if not incomplete:
            return None, set()
        last = max(last for _path, last, _in_period in found)
        return timezone.localdate(MergeHistoryState.week_start(last, weeks=1)), incomplete


class _Commit(NamedTuple):
    repository: int
    merged_at: datetime
    iid: int
    by_bot_user: bool | None
    is_read: bool
    sha: str
    authored_at: datetime


class NewChanges:
    """The merges of the ``covered`` repositories that brought in a commit of DAIV's no earlier merge had, on any
    branch. A commit is known again by its sha, by its author time, which a rebase keeps, or as what an earlier merge
    or squash produced."""

    def __init__(self, covered: Collection[int]) -> None:
        self._covered = covered

    def merged_in(self, weeks: Weeks) -> dict[int, MergedChanges]:
        """By repository; one without a new change isn't there."""
        merges: defaultdict[tuple[int, datetime, int], list[_Commit]] = defaultdict(list)
        for row in self._commits(weeks.end):
            commit = _Commit(*row)
            merges[commit.repository, commit.merged_at, commit.iid].append(commit)
        produced = self._produced(weeks.end)
        seen: defaultdict[int, set[str | datetime]] = defaultdict(set)
        changes: defaultdict[int, MergedChanges] = defaultdict(MergedChanges)
        for key in sorted(merges.keys() | produced.keys()):
            repository, merged_at, _iid = key
            commits, known = merges.get(key, []), seen[repository]
            is_new = any(commit.sha not in known and commit.authored_at not in known for commit in commits)
            is_read = all(commit.is_read for commit in commits)
            if is_new and is_read and merged_at >= weeks.start:
                by_daiv = bool(commits[0].by_bot_user)
                changes[repository] += MergedChanges(int(by_daiv), int(not by_daiv))
            known.update(produced.get(key, ()))
            for commit in commits:
                known.update((commit.sha, commit.authored_at))
        return dict(changes)

    def _commits(self, end: datetime):
        return (
            DaivCommit.objects
            .filter(
                merge_request__sync__in=self._covered,
                merge_request__state=HistoryMergeRequest.State.MERGED,
                merge_request__merged_at__lt=end,
            )
            .annotate(is_read=Q(merge_request__authorship_sha=F("merge_request__head_sha")))
            .values_list(
                "merge_request__sync",
                "merge_request__merged_at",
                "merge_request__iid",
                "merge_request__author__is_bot_user",
                "is_read",
                "sha",
                "authored_at",
            )
            .order_by()
        )

    def _produced(self, end: datetime) -> dict[tuple[int, datetime, int], list[str]]:
        """The commits each merge produced, of the merges that produced one held as DAIV's."""
        shas = DaivCommit.objects.values("sha")
        rows = HistoryMergeRequest.objects.filter(
            Q(merge_commit_sha__in=shas) | Q(squash_commit_sha__in=shas),
            sync__in=self._covered,
            state=HistoryMergeRequest.State.MERGED,
            merged_at__lt=end,
        ).values_list("sync", "merged_at", "iid", "merge_commit_sha", "squash_commit_sha")
        return {(repository, merged_at, iid): shas for repository, merged_at, iid, *shas in rows.order_by()}
