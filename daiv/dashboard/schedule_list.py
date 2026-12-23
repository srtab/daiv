"""The schedule list's rows: each schedule's state, its next-run slot and the strip of its newest firings.

A firing is one dispatch of a schedule, cron or Run now: it starts one run per repository, and those runs share a
``batch_id``. A legacy run with no ``batch_id`` is a firing of its own.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import cached_property, reduce
from operator import attrgetter, itemgetter, or_
from typing import TYPE_CHECKING, Any, cast

from django.db.models import Case, Count, Exists, F, Func, IntegerField, OuterRef, Q, QuerySet, Subquery, When
from django.db.models.functions import Coalesce
from django.db.models.lookups import LessThanOrEqual
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext, ngettext_lazy

from notifications.choices import EnvelopeStatus
from notifications.outcomes import ENVELOPE_OUTCOMES, Outcome
from sessions.filters import ARCHIVED_INCLUDED
from sessions.models import Run, RunStatus, Session, SessionOrigin, SessionStatus
from sessions.validators import MAX_REPOS_PER_BATCH

from schedules.cadence import countdown
from schedules.models import FAILING, FIRED_ONE_OFF, PAUSED, ScheduledJob

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from accounts.models import User


STRIP_LENGTH = 14
NARROW_WIDTH = 20
RUNNING = Outcome("running", cast("str", gettext_lazy("Running")), "", "running")
DONE = Outcome("done", cast("str", gettext_lazy("Done")), "", "done")
STOPPED = Outcome("stopped", cast("str", gettext_lazy("Stopped")), "", "stopped")

_NEWEST_SESSIONS = STRIP_LENGTH * NARROW_WIDTH
_NEWEST_WIDE_SESSIONS = STRIP_LENGTH * MAX_REPOS_PER_BATCH
_ACTIVE_STATUSES = (RunStatus.QUEUED, RunStatus.READY, RunStatus.RUNNING)
_STATUS_OUTCOMES = {
    RunStatus.WAITING_INPUT: ENVELOPE_OUTCOMES[EnvelopeStatus.NEEDS_INPUT],
    RunStatus.FAILED: ENVELOPE_OUTCOMES[EnvelopeStatus.FAILED],
    RunStatus.SUCCESSFUL: DONE,
    SessionStatus.STOPPED: STOPPED,
}
_WORST_FIRST = (
    RUNNING,
    *(ENVELOPE_OUTCOMES[status] for status in EnvelopeStatus.worst_first() if status != EnvelopeStatus.ALL_CLEAR),
    STOPPED,
    DONE,
    ENVELOPE_OUTCOMES[EnvelopeStatus.ALL_CLEAR],
)
_RANK = {outcome.key: rank for rank, outcome in enumerate(_WORST_FIRST)}
_STATES = ("failing", "running", "active", "paused", "fired")
_STATE_TONES = {"failing": "failed", "running": "running", "active": "success"}
_STATE_RANK = Case(
    When(FAILING, then=_STATES.index("failing")),
    When(FIRED_ONE_OFF, then=_STATES.index("fired")),
    When(running=True, then=_STATES.index("running")),
    When(is_enabled=False, then=_STATES.index("paused")),
    default=_STATES.index("active"),
)
COUNT_PHRASES = {
    RUNNING.key: ngettext_lazy("%(count)d running", "%(count)d running", "count"),
    DONE.key: ngettext_lazy("%(count)d done", "%(count)d done", "count"),
    STOPPED.key: ngettext_lazy("%(count)d stopped", "%(count)d stopped", "count"),
    EnvelopeStatus.FAILED: ngettext_lazy("%(count)d failed", "%(count)d failed", "count"),
    EnvelopeStatus.NEEDS_INPUT: ngettext_lazy("%(count)d needs input", "%(count)d need input", "count"),
    EnvelopeStatus.FOUND_ISSUES: ngettext_lazy("%(count)d found issues", "%(count)d found issues", "count"),
    EnvelopeStatus.NEEDS_ATTENTION: ngettext_lazy("%(count)d needs attention", "%(count)d need attention", "count"),
    EnvelopeStatus.ALL_CLEAR: ngettext_lazy("%(count)d all clear", "%(count)d all clear", "count"),
}


def run_outcome(status: str, envelope_status: str | None) -> Outcome:
    """A run's classification when it has one, else what its ``SessionStatus`` says: no classification yet, or a legacy
    run. A stopped run is stopped whatever its classification, which calls it failed."""
    if status != SessionStatus.STOPPED and envelope_status in ENVELOPE_OUTCOMES:
        return ENVELOPE_OUTCOMES[envelope_status]
    return _STATUS_OUTCOMES.get(status, RUNNING)


def _worst_first(outcomes: Counter[str]) -> list[str]:
    return sorted(outcomes, key=_RANK.__getitem__)


class _JSONArrayLength(Func):
    function = "jsonb_array_length"

    def as_sqlite(self, compiler, connection, **extra_context):
        return super().as_sql(compiler, connection, function="json_array_length", **extra_context)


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

    @property
    def tone(self) -> str:
        """The ``status-dot-*`` / ``status-badge-*`` variant of the row's state."""
        return _STATE_TONES.get(self.state, "pending")


@dataclass(frozen=True, slots=True)
class ScheduleCounts:
    total: int
    running: int
    active: int
    failing: int
    paused: int
    finished: int


class ScheduleBoard:
    """The schedules ``user`` may manage, in the list's order, and the rows the list shows for them."""

    def __init__(self, user: User, *, now: datetime | None = None) -> None:
        self.user = user
        self.now = now or timezone.now()

    @cached_property
    def _visible_sessions(self) -> QuerySet[Session]:
        """Resolved once: building it reads the viewer's platform identity."""
        return Session.objects.visible_to(self.user)

    def queryset(self) -> QuerySet[ScheduledJob]:
        """Can't run first, then running, active by next run, paused, and fired one-offs; newest first within each."""
        newest = Session.objects.filter(scheduled_job=OuterRef("pk")).order_by("-created_at")
        return (
            ScheduledJob.objects
            .by_owner(self.user)
            .annotate(running=self._running())
            .annotate(
                state_rank=_STATE_RANK,
                strip_since=self.newest_sessions_since(newest, narrow=_NEWEST_SESSIONS, wide=_NEWEST_WIDE_SESSIONS),
            )
            .order_by("state_rank", F("next_run_at").asc(nulls_last=True), "-created")
            .select_related("user")
            .prefetch_related("subscribers")
        )

    def counts(self) -> ScheduleCounts:
        """How many schedules are in each state, over all of them, not one page. Active, failing, paused and finished
        add up to the total; running ones count again as what they otherwise are."""
        return ScheduleCounts(
            **ScheduledJob.objects.by_owner(self.user).aggregate(
                total=Count("pk"),
                running=Count("pk", filter=Q(self._running())),
                active=Count("pk", filter=Q(is_enabled=True) & ~FAILING & ~FIRED_ONE_OFF),
                failing=Count("pk", filter=FAILING),
                paused=Count("pk", filter=PAUSED),
                finished=Count("pk", filter=FIRED_ONE_OFF & ~FAILING),
            )
        )

    def rows(self, schedules: Sequence[ScheduledJob]) -> list[BoardRow]:
        """A row per schedule; ``schedules`` come from :meth:`queryset`, whose annotations the rows read."""
        firings = self._firings(schedules) if schedules else {}
        return [self._row(schedule, firings.get(schedule.pk, [])) for schedule in schedules]

    def firings_count(self, schedule: ScheduledJob) -> int:
        """Every firing of ``schedule`` the viewer may see, cron and Run now alike, unlike ``run_count``."""
        return Run.objects.filter(
            session__in=self._visible_sessions, session__scheduled_job=schedule, trigger_type=SessionOrigin.SCHEDULE
        ).aggregate(count=Count(Coalesce("batch_id", "pk"), distinct=True))["count"]

    @staticmethod
    def newest_sessions_since(newest: QuerySet[Session], *, narrow: int, wide: int) -> Case:
        """When a schedule's last firings start among ``newest``, its sessions newest first: at its ``narrow``-th
        session while it lists up to ``NARROW_WIDTH`` repositories, else at its ``wide``-th.

        Sized by the schedule's saved width, not the hand-off limit, so a wide schedule's firings show whole and a
        narrow one reads no more sessions than its firings hold. Postgres runs only the subquery the case picks.
        """

        def nth(position: int) -> Subquery:
            return Subquery(newest.values("created_at")[position - 1 : position])

        return Case(
            When(
                LessThanOrEqual(_JSONArrayLength("repos", output_field=IntegerField()), NARROW_WIDTH), then=nth(narrow)
            ),
            default=nth(wide),
        )

    @staticmethod
    def _running() -> Exists:
        return Exists(
            Run.objects.filter(
                session__scheduled_job=OuterRef("pk"), trigger_type=SessionOrigin.SCHEDULE, status__in=_ACTIVE_STATUSES
            )
        )

    def _firings(self, schedules: Sequence[ScheduledJob]) -> dict[int, list[Firing]]:
        """Each schedule's newest ``STRIP_LENGTH`` firings, oldest first, from the sessions the viewer may see.

        A firing starts one session per repository, so each schedule's newest sessions, as many as
        :meth:`newest_sessions_since` sizes for its width, reach its newest firings; they are picked from those alone,
        so the cost stays flat as history grows, then read whole.
        """
        visible = self._visible_sessions
        keys = self._newest_firings(schedules, visible)
        if not keys:
            return {}
        runs = (
            Run.objects
            .filter(
                Q(batch_id__in=keys) | Q(pk__in=keys, batch_id__isnull=True),
                session__in=visible,
                trigger_type=SessionOrigin.SCHEDULE,
            )
            .with_session_status()
            .order_by()
            .values_list(
                "pk",
                "batch_id",
                "created_at",
                "session_status",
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
            )
            for schedule_id, batches in grouped.items()
        }

    def _newest_firings(self, schedules: Sequence[ScheduledJob], visible: QuerySet[Session]) -> list[Any]:
        """The keys of each schedule's newest ``STRIP_LENGTH`` firings among its newest sessions, since its
        ``strip_since``: a firing's ``batch_id``, or a legacy run's pk.

        Each session's first schedule run is a lookup of its own, not a join, which Postgres would serve by reading
        every run.
        """
        first = Run.objects.filter(session=OuterRef("pk"), trigger_type=SessionOrigin.SCHEDULE).order_by("created_at")
        rows = (
            visible
            .filter(reduce(or_, (self._newest_sessions_of(schedule) for schedule in schedules)))
            .order_by()
            .annotate(firing=Subquery(first.annotate(key=Coalesce("batch_id", "pk")).values("key")[:1]))
            .values_list("scheduled_job_id", "firing", "created_at")
        )
        fired: dict[int, dict[Any, datetime]] = defaultdict(dict)
        for schedule_id, key, created_at in rows:
            if key is not None:
                fired[schedule_id][key] = min(created_at, fired[schedule_id].get(key, created_at))
        return [key for batches in fired.values() for key in sorted(batches, key=batches.__getitem__)[-STRIP_LENGTH:]]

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
        return _STATES[schedule.state_rank]  # ty: ignore[missing-attribute]

    @staticmethod
    def ran_text(moment: datetime | None) -> str:
        """What the row of a one-off that ran at ``moment`` says."""
        when = date_format(timezone.localtime(moment), "MONTH_DAY_FORMAT") if moment else ""
        return _("Ran %(when)s") % {"when": when}

    def _slot(self, schedule: ScheduledJob, state: str) -> tuple[str, str]:
        """The slot's text and its tooltip."""
        next_run = ""
        if schedule.next_run_at:
            local = timezone.localtime(schedule.next_run_at)
            when = f"{date_format(local, 'D')}, {date_format(local, 'SHORT_DATETIME_FORMAT')}"
            next_run = _("Next run %(when)s") % {"when": when}
        if state == "running":
            return _("Running"), next_run
        if state == "failing":
            return _("Can't run"), schedule.dispatch_error_message
        if state == "fired":
            return self.ran_text(schedule.last_run_at or schedule.run_at), ""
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
            COUNT_PHRASES[key] % {"count": counts[key]}
            for key in sorted(_worst_first(counts), key=lambda key: -counts[key])
        )
        return ngettext("Last %(count)d run: %(parts)s", "Last %(count)d runs: %(parts)s", len(firings)) % {
            "count": len(firings),
            "parts": parts,
        }
