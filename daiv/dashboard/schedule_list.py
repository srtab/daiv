"""The schedule list's rows: each schedule's state, its next-run slot and the strip of its newest firings.

A firing is one dispatch of a schedule, cron or Run now: it starts one run per repository, and those runs share a
``batch_id``. A legacy run with no ``batch_id`` is a firing of its own.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import reduce
from operator import attrgetter, itemgetter, or_
from typing import TYPE_CHECKING, Any, cast

from django.db.models import Case, Count, Exists, F, OuterRef, Q, QuerySet, Subquery, When
from django.urls import reverse
from django.utils import dateformat, timezone
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext, ngettext_lazy

from notifications.choices import EnvelopeStatus
from notifications.outcomes import ENVELOPE_OUTCOMES, Outcome
from sessions.filters import ARCHIVED_INCLUDED
from sessions.models import Run, RunStatus, Session, SessionOrigin
from sessions.validators import MAX_REPOS_PER_BATCH

from schedules.models import FAILING, FIRED_ONE_OFF, ScheduledJob

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime, timedelta

    from accounts.models import User


STRIP_LENGTH = 14
RUNNING = Outcome("running", cast("str", gettext_lazy("Running")), "", "running")
DONE = Outcome("done", cast("str", gettext_lazy("Done")), "", "done")

_NEWEST_SESSIONS = STRIP_LENGTH * MAX_REPOS_PER_BATCH
_ACTIVE_STATUSES = (RunStatus.QUEUED, RunStatus.READY, RunStatus.RUNNING)
_STATUS_OUTCOMES = {
    RunStatus.WAITING_INPUT: ENVELOPE_OUTCOMES[EnvelopeStatus.NEEDS_INPUT],
    RunStatus.FAILED: ENVELOPE_OUTCOMES[EnvelopeStatus.FAILED],
    RunStatus.SUCCESSFUL: DONE,
}
_WORST_FIRST = (
    RUNNING,
    *(ENVELOPE_OUTCOMES[status] for status in EnvelopeStatus.worst_first() if status != EnvelopeStatus.ALL_CLEAR),
    DONE,
    ENVELOPE_OUTCOMES[EnvelopeStatus.ALL_CLEAR],
)
_RANK = {outcome.key: rank for rank, outcome in enumerate(_WORST_FIRST)}
_STATE_RANK = Case(
    When(FAILING, then=0),
    When(FIRED_ONE_OFF, then=4),
    When(running=True, then=1),
    When(is_enabled=False, then=3),
    default=2,
)
_COUNT_PHRASES = {
    RUNNING.key: ngettext_lazy("%(count)d running", "%(count)d running", "count"),
    DONE.key: ngettext_lazy("%(count)d done", "%(count)d done", "count"),
    EnvelopeStatus.FAILED: ngettext_lazy("%(count)d failed", "%(count)d failed", "count"),
    EnvelopeStatus.NEEDS_INPUT: ngettext_lazy("%(count)d needs input", "%(count)d need input", "count"),
    EnvelopeStatus.FOUND_ISSUES: ngettext_lazy("%(count)d found issues", "%(count)d found issues", "count"),
    EnvelopeStatus.NEEDS_ATTENTION: ngettext_lazy("%(count)d needs attention", "%(count)d need attention", "count"),
    EnvelopeStatus.ALL_CLEAR: ngettext_lazy("%(count)d all clear", "%(count)d all clear", "count"),
}


def run_outcome(status: str, envelope_status: str | None) -> Outcome:
    """A run's classification when it has one, else what its status says: no classification yet, or a legacy run."""
    if envelope_status in ENVELOPE_OUTCOMES:
        return ENVELOPE_OUTCOMES[envelope_status]
    return _STATUS_OUTCOMES.get(status, RUNNING)


def countdown_formats() -> dict[str, str]:
    """The countdown's wordings, shared with ``schedule-countdown.js``, which rewrites it once a minute."""
    return {
        "due": _("due now"),
        "days": _("in %(days)d d %(hours)d h"),
        "hours": _("in %(hours)d h %(minutes)d m"),
        "minutes": _("in %(minutes)d m"),
    }


def countdown(delta: timedelta) -> str:
    """``delta`` as the slot reads it, each unit floored; ``due now`` once it is under a minute or has passed."""
    formats = countdown_formats()
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return formats["due"]
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    if days:
        return formats["days"] % {"days": days, "hours": hours}
    if hours:
        return formats["hours"] % {"hours": hours, "minutes": minutes}
    return formats["minutes"] % {"minutes": minutes}


def _worst_first(outcomes: Counter[str]) -> list[str]:
    return sorted(outcomes, key=_RANK.__getitem__)


@dataclass(frozen=True, slots=True)
class StripRun:
    thread_id: str
    repo_id: str
    outcome: Outcome
    summary: str


@dataclass(frozen=True, slots=True)
class Firing:
    batch_id: str
    fired_at: datetime
    runs: tuple[StripRun, ...]

    @property
    def outcome(self) -> Outcome:
        """Running while any of its runs is, otherwise its worst run's."""
        return min((run.outcome for run in self.runs), key=lambda outcome: _RANK[outcome.key])

    @property
    def breakdown(self) -> tuple[tuple[Outcome, int], ...]:
        """Each outcome its runs reached and how many reached it, worst first."""
        counts = Counter(run.outcome.key for run in self.runs)
        outcomes = {run.outcome.key: run.outcome for run in self.runs}
        return tuple((outcomes[key], counts[key]) for key in _worst_first(counts))

    @property
    def url(self) -> str:
        if len(self.runs) == 1:
            return reverse("session_detail", kwargs={"thread_id": self.runs[0].thread_id})
        return reverse("session_list") + "?" + urlencode({"batch": self.batch_id, "archived": ARCHIVED_INCLUDED})


@dataclass(frozen=True, slots=True)
class BoardRow:
    schedule: ScheduledJob
    state: str
    firings: tuple[Firing | None, ...]
    slot_text: str
    slot_title: str
    strip_label: str


@dataclass(frozen=True, slots=True)
class ScheduleCounts:
    total: int
    running: int
    active: int
    failing: int
    paused: int


class ScheduleBoard:
    """The schedules ``user`` may manage, in the list's order, and the rows the list shows for them."""

    def __init__(self, user: User, *, now: datetime | None = None) -> None:
        self.user = user
        self.now = now or timezone.now()

    def queryset(self) -> QuerySet[ScheduledJob]:
        """Can't run first, then running, active by next run, paused, and fired one-offs; newest first within each."""
        newest = Session.objects.filter(scheduled_job=OuterRef("pk")).order_by("-created_at")
        return (
            ScheduledJob.objects
            .by_owner(self.user)
            .annotate(running=self._running())
            .annotate(
                state_rank=_STATE_RANK,
                strip_since=Subquery(newest.values("created_at")[_NEWEST_SESSIONS - 1 : _NEWEST_SESSIONS]),
            )
            .order_by("state_rank", F("next_run_at").asc(nulls_last=True), "-created")
            .select_related("user")
            .prefetch_related("subscribers")
        )

    def counts(self) -> ScheduleCounts:
        """How many schedules are in each state, over all of them, not one page; running ones also count as active."""
        return ScheduleCounts(
            **ScheduledJob.objects.by_owner(self.user).aggregate(
                total=Count("pk"),
                running=Count("pk", filter=Q(self._running())),
                active=Count("pk", filter=Q(is_enabled=True) & ~FAILING),
                failing=Count("pk", filter=FAILING),
                paused=Count("pk", filter=Q(is_enabled=False) & ~FAILING & ~FIRED_ONE_OFF),
            )
        )

    def rows(self, schedules: Sequence[ScheduledJob]) -> list[BoardRow]:
        """A row per schedule; ``schedules`` come from :meth:`queryset`, whose annotations the rows read."""
        firings = self._firings(schedules) if schedules else {}
        return [self._row(schedule, firings.get(schedule.pk, [])) for schedule in schedules]

    @staticmethod
    def _running() -> Exists:
        return Exists(
            Run.objects.filter(
                session__scheduled_job=OuterRef("pk"), trigger_type=SessionOrigin.SCHEDULE, status__in=_ACTIVE_STATUSES
            )
        )

    def _firings(self, schedules: Sequence[ScheduledJob]) -> dict[int, list[Firing]]:
        """Each schedule's newest ``STRIP_LENGTH`` firings, oldest first, from the sessions the viewer may see.

        A firing starts one session per repository, so each schedule's ``_NEWEST_SESSIONS`` newest sessions reach its
        newest firings; they are picked from those alone, so the cost stays flat as history grows, then read whole.
        """
        visible = Session.objects.visible_to(self.user)
        keys = [key for keys in self._newest_firings(schedules, visible).values() for key in keys]
        if not keys:
            return {}
        runs = (
            Run.objects
            .filter(
                Q(batch_id__in=keys) | Q(pk__in=keys, batch_id__isnull=True),
                session__in=visible,
                trigger_type=SessionOrigin.SCHEDULE,
            )
            .order_by()
            .values_list(
                "pk",
                "batch_id",
                "created_at",
                "status",
                "repo_id",
                "session_id",
                "session__scheduled_job_id",
                "envelope__status",
                "envelope__summary",
            )
        )
        grouped: dict[int, dict[Any, list[tuple[datetime, StripRun]]]] = defaultdict(lambda: defaultdict(list))
        for pk, batch_id, created_at, status, repo_id, thread_id, schedule_id, envelope_status, summary in runs:
            run = StripRun(thread_id, repo_id, run_outcome(status, envelope_status), summary or "")
            grouped[schedule_id][batch_id or pk].append((created_at, run))
        return {
            schedule_id: sorted(
                (
                    Firing(
                        batch_id=str(key),
                        fired_at=min(created_at for created_at, _run in members),
                        runs=tuple(run for _created_at, run in sorted(members, key=itemgetter(0))),
                    )
                    for key, members in batches.items()
                ),
                key=attrgetter("fired_at"),
            )[-STRIP_LENGTH:]
            for schedule_id, batches in grouped.items()
        }

    def _newest_firings(self, schedules: Sequence[ScheduledJob], visible: QuerySet[Session]) -> dict[int, list[Any]]:
        """Each schedule's newest ``STRIP_LENGTH`` firings among its ``_NEWEST_SESSIONS`` newest sessions, by key: the
        firing's ``batch_id``, or a legacy run's pk.

        Each session's first schedule run is a lookup of its own, not a join, which Postgres would serve by reading
        every run.
        """
        first = Run.objects.filter(session=OuterRef("pk"), trigger_type=SessionOrigin.SCHEDULE).order_by("created_at")
        rows = (
            visible
            .filter(reduce(or_, (self._newest_sessions_of(schedule) for schedule in schedules)))
            .order_by()
            .annotate(first_batch=Subquery(first.values("batch_id")[:1]), first_run=Subquery(first.values("pk")[:1]))
            .values_list("scheduled_job_id", "first_batch", "first_run", "created_at")
        )
        fired: dict[int, dict[Any, datetime]] = defaultdict(dict)
        for schedule_id, batch_id, run_id, created_at in rows:
            if run_id is not None:
                key = batch_id or run_id
                fired[schedule_id][key] = min(created_at, fired[schedule_id].get(key, created_at))
        return {
            schedule_id: sorted(batches, key=batches.__getitem__)[-STRIP_LENGTH:]
            for schedule_id, batches in fired.items()
        }

    @staticmethod
    def _newest_sessions_of(schedule: ScheduledJob) -> Q:
        newest = Q(scheduled_job_id=schedule.pk)
        since = schedule.strip_since  # ty: ignore[missing-attribute]
        return newest & Q(created_at__gte=since) if since is not None else newest

    def _row(self, schedule: ScheduledJob, firings: list[Firing]) -> BoardRow:
        state = self._state(schedule)
        slot_text, slot_title = self._slot(schedule, state)
        return BoardRow(
            schedule=schedule,
            state=state,
            firings=(None,) * (STRIP_LENGTH - len(firings)) + tuple(firings),
            slot_text=slot_text,
            slot_title=slot_title,
            strip_label=self._strip_label(firings),
        )

    @staticmethod
    def _state(schedule: ScheduledJob) -> str:
        """The row's state, in ``_STATE_RANK``'s precedence so the row reads the group it sorts into."""
        if schedule.is_failing:
            return "failing"
        if schedule.is_fired_one_off:
            return "fired"
        if schedule.running:  # ty: ignore[missing-attribute]
            return "running"
        if not schedule.is_enabled:
            return "paused"
        return "active"

    def _slot(self, schedule: ScheduledJob, state: str) -> tuple[str, str]:
        """The slot's text and its tooltip."""
        next_run = ""
        if schedule.next_run_at:
            when = dateformat.format(timezone.localtime(schedule.next_run_at), "D, M j, H:i")
            next_run = _("Next run %(when)s") % {"when": when}
        if state == "running":
            return _("Running"), next_run
        if state == "failing":
            return _("Can't run"), schedule.dispatch_error_message
        if state == "fired":
            ran = schedule.last_run_at or schedule.run_at
            when = dateformat.format(timezone.localtime(ran), "M j") if ran else ""
            return _("Ran %(when)s") % {"when": when}, ""
        if state == "paused":
            return _("Paused"), ""
        if schedule.next_run_at is None:
            return "", ""
        return countdown(schedule.next_run_at - self.now), next_run

    @staticmethod
    def _strip_label(firings: list[Firing]) -> str:
        """What the strip shows, for screen readers: its outcomes, most frequent first."""
        if not firings:
            return _("No runs yet")
        counts = Counter(firing.outcome.key for firing in firings)
        parts = ", ".join(
            _COUNT_PHRASES[key] % {"count": counts[key]}
            for key in sorted(_worst_first(counts), key=lambda key: -counts[key])
        )
        return ngettext("Last %(count)d run: %(parts)s", "Last %(count)d runs: %(parts)s", len(firings)) % {
            "count": len(firings),
            "parts": parts,
        }
