"""What a Usage tab shows of a set of uses: how often, from what, where and by whom, over a period and the one before.

A use's person and trigger type are those of the run it names. A use that names none, or a deleted one, reads
"Not known".
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from functools import cached_property
from typing import TYPE_CHECKING, ClassVar, cast

from django.db.models import Count, F, Max, OuterRef, Subquery
from django.db.models.functions import TruncDate
from django.utils import timezone
from django.utils.formats import date_format, number_format
from django.utils.translation import gettext, ngettext

from sessions.models import Run, SessionOrigin

from accounts.models import User
from dashboard.insights import PERIOD_CHOICES, PERIOD_DAYS, Window

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import date, datetime

    from skills.models import SkillInvocationQuerySet


@dataclass(frozen=True)
class UsageTile:
    count: int
    label: str
    change: str


@dataclass(frozen=True)
class UsageBar:
    """The uses of the days from ``start`` to ``end``, both included."""

    start: date
    end: date
    count: int
    height: int
    """In percent of the chart's height."""
    side: str
    """Which edge of the chart its card opens away from: ``start``, ``end`` or, for neither, ``middle``."""

    @property
    def days(self) -> str:
        return Window(self.start, self.end).label

    @property
    def uses(self) -> str:
        return ngettext("%(count)s use", "%(count)s uses", self.count) % {"count": number_format(self.count)}


@dataclass(frozen=True)
class RankedRow:
    label: str
    count: int
    share: float
    """In percent of the highest row's count."""


@dataclass(frozen=True)
class RankedList:
    title: str
    rows: list[RankedRow]
    more: str
    """How many rows are left out, and their uses together; empty when none is."""


@dataclass(frozen=True)
class UsageRun:
    """A run that made one of the uses."""

    run: Run
    used_at: datetime

    @property
    def title(self) -> str:
        return self.run.title or self.run.session.title

    @property
    def person(self) -> str:
        return SkillUsage.name_of(self.run.user)


class SkillUsage:
    """The figures of ``uses``, each read from the database when it is first asked for.

    Args:
        uses: The uses to count.
        period: One of ``PERIODS``; any other value gives ``DEFAULT_PERIOD``.
        shows_people: Whether to count and list people.
    """

    PERIODS: ClassVar[tuple[str, ...]] = ("7d", "30d", "90d")
    DEFAULT_PERIOD: ClassVar[str] = "30d"
    MAX_DAILY_BARS: ClassVar[int] = 30
    # A chart whose highest bar is one or two uses would otherwise look as busy as any.
    MIN_SCALE: ClassVar[int] = 4
    RANKED_ROWS: ClassVar[int] = 5
    RECENT_RUNS: ClassVar[int] = 8

    def __init__(self, uses: SkillInvocationQuerySet, period: str = DEFAULT_PERIOD, *, shows_people: bool) -> None:
        self._uses = uses
        self.period = period if period in self.PERIODS else self.DEFAULT_PERIOD
        self.shows_people = shows_people
        self.days = cast("int", PERIOD_DAYS[self.period])
        self._last = timezone.localdate()
        self._first = self._last - timedelta(days=self.days - 1)
        self._window = Window(self._first, self._last)
        # Whole days, unlike ``Window.previous``, which cuts today's counterpart at the time of day.
        self._previous = Window(self._first - timedelta(days=self.days), self._first - timedelta(days=1))

    @property
    def periods(self) -> list[dict[str, str]]:
        return [{"key": key, "label": str(label)} for key, label, _days in PERIOD_CHOICES if key in self.PERIODS]

    @cached_property
    def total(self) -> int:
        """Every use, whatever the period."""
        return self._uses.count()

    @cached_property
    def tiles(self) -> list[UsageTile]:
        now, before = self._window.date_q("created"), self._previous.date_q("created")
        counted = {"uses": Count("pk", filter=now), "uses_before": Count("pk", filter=before)}
        fields = {"repositories": "repo_slug"} | ({"people": "person_id"} if self.shows_people else {})
        for name, field in fields.items():
            counted[name] = Count(field, distinct=True, filter=now)
            counted[f"{name}_before"] = Count(field, distinct=True, filter=before)
        totals = self._with_run(self._uses.filter(now | before)).aggregate(**counted)

        def tile(name: str, label: str) -> UsageTile:
            return UsageTile(totals[name], label, self._change(totals[name], totals[f"{name}_before"]))

        tiles = [tile("uses", ngettext("use", "uses", totals["uses"]))]
        if self.shows_people:
            tiles.append(tile("people", ngettext("person", "people", totals["people"])))
        tiles.append(tile("repositories", ngettext("repository", "repositories", totals["repositories"])))
        return tiles

    @property
    def is_by_week(self) -> bool:
        return self.days > self.MAX_DAILY_BARS

    @cached_property
    def bars(self) -> list[UsageBar]:
        """One a day, or one per seven days, the last of which ends today."""
        by_day = dict(self._in_period.annotate(day=TruncDate("created")).values_list("day").annotate(n=Count("pk")))
        step = 7 if self.is_by_week else 1
        ends = [self._last - timedelta(days=ago) for ago in reversed(range(0, self.days, step))]
        spans = [(max(self._first, end - timedelta(days=step - 1)), end) for end in ends]
        counts = [sum(n for day, n in by_day.items() if start <= day <= end) for start, end in spans]
        scale = max(self.MIN_SCALE, *counts)
        return [
            UsageBar(start, end, count, round(count / scale * 100), self._side(index, len(spans)))
            for index, ((start, end), count) in enumerate(zip(spans, counts, strict=True))
        ]

    @property
    def axis(self) -> list[str]:
        """The labels under the chart: its first day, its middle one and today."""
        middle = self._last - timedelta(days=self.days // 2)
        return [date_format(day, "MONTH_DAY_FORMAT") for day in (self._first, middle)] + [gettext("Today")]

    @cached_property
    def lists(self) -> list[RankedList]:
        """Empty when the period has no use."""
        trigger_types = self._ranked("trigger_type")
        if not trigger_types:
            return []
        lists = [
            self._list(gettext("Started from"), trigger_types, dict(SessionOrigin.choices)),
            self._list(gettext("Repositories"), self._ranked("repo_slug")),
        ]
        if self.shows_people:
            people = self._ranked("person_id")
            users = User.objects.in_bulk([pk for pk, _ in people[: self.RANKED_ROWS] if pk is not None])
            names = {pk: self.name_of(user) for pk, user in users.items()}
            lists.append(self._list(gettext("People"), people, names))
        return lists

    @cached_property
    def recent_runs(self) -> list[UsageRun]:
        """The runs that made the latest uses, whatever the period."""
        used_at = dict(
            self._uses
            .filter(run_id__in=Run.objects.values("pk"))
            .values_list("run_id")
            .annotate(used_at=Max("created"))
            .order_by("-used_at", "run_id")[: self.RECENT_RUNS]
        )
        runs = (
            Run.objects
            .select_related("session", "user")
            .only("trigger_type", "title", "repo_id", "session__title", "user__name", "user__email", "user__username")
            .with_session_status()
            .in_bulk(used_at)
        )
        return [UsageRun(runs[pk], moment) for pk, moment in used_at.items() if pk in runs]

    @staticmethod
    def name_of(user: User | None) -> str:
        return gettext("Not known") if user is None else user.name or user.email or user.username

    @property
    def _in_period(self) -> SkillInvocationQuerySet:
        return self._uses.filter(self._window.date_q("created"))

    @staticmethod
    def _with_run(uses: SkillInvocationQuerySet) -> SkillInvocationQuerySet:
        """``uses`` with the ``person_id`` and the ``trigger_type`` of each one's run, null when they aren't known."""
        run = Run.objects.filter(pk=OuterRef("run_id")).order_by()
        return uses.annotate(
            person_id=Subquery(run.values("user_id")), trigger_type=Subquery(run.values("trigger_type"))
        )

    def _change(self, count: int, before: int) -> str:
        if count == before:
            return gettext("same as the %(days)s days before") % {"days": self.days}
        if count > before:
            text = gettext("up from %(count)s in the %(days)s days before")
        else:
            text = gettext("down from %(count)s in the %(days)s days before")
        return text % {"count": number_format(before), "days": self.days}

    @staticmethod
    def _side(index: int, bars: int) -> str:
        if index < bars / 4:
            return "start"
        return "end" if index >= bars * 3 / 4 else "middle"

    def _ranked(self, field: str) -> list[tuple[str | int | None, int]]:
        """Each value of ``field`` with its uses in the period, the most used first."""
        uses = self._with_run(self._in_period).values_list(field).annotate(n=Count("pk"))
        return list(uses.order_by("-n", F(field).asc(nulls_last=True)))

    def _list(
        self, title: str, ranked: list[tuple[str | int | None, int]], labels: Mapping[str | int, object] | None = None
    ) -> RankedList:
        top, rest = ranked[: self.RANKED_ROWS], ranked[self.RANKED_ROWS :]
        highest = top[0][1]
        rows = [
            RankedRow(
                str(key if labels is None else labels.get(key) or gettext("Not known")),
                count,
                round(count / highest * 100, 1),
            )
            for key, count in top
        ]
        more = ""
        if rest:
            uses = sum(count for _, count in rest)
            more = gettext("%(count)s more · %(uses)s") % {
                "count": number_format(len(rest)),
                "uses": number_format(uses),
            }
        return RankedList(title, rows, more)
