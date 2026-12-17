"""The rows the sidebar lists: what needs the user, their own sessions, each with the jobs it delegated, and their
schedules, each with its recent firings."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cached_property, reduce
from operator import attrgetter, or_
from typing import TYPE_CHECKING, Any

from django.db import Error as DatabaseError
from django.db.models import (
    Case,
    Exists,
    F,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
    prefetch_related_objects,
)
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, ngettext_lazy

from notifications.choices import EnvelopeStatus
from notifications.needs_you import NeedsYou
from sessions.models import Run, RunStatus, Session, SessionOrigin, SessionRepository, SessionStatus
from sessions.templatetags.session_tags import attach_merge_request_states, session_merge_request
from sessions.validators import MAX_REPOS_PER_BATCH

from codebase.authorization import runnable_repo_ids
from codebase.models import ServiceAccountRepository
from dashboard.schedule_list import COUNT_PHRASES, NARROW_WIDTH, RUNNING, ScheduleBoard
from schedules.models import FAILING, FIRED_ONE_OFF, PAUSED, ScheduledJob

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from notifications.needs_you import NeedsYouItem

    from accounts.models import User


NEEDS_YOU_LIMIT = 3
SESSIONS_PAGE = 8
SESSIONS_MAX = 80
JOBS_LIMIT = 10
JOB_STATES_LIMIT = 2
STATE_WORD_STATUSES = frozenset({RunStatus.RUNNING, RunStatus.WAITING_INPUT, RunStatus.FAILED})
SCHEDULES_LIMIT = 10
FIRINGS_PER_SCHEDULE = 3
FIRED_WITHIN = timedelta(days=14)
WORST_FIRST = (
    SessionStatus.FAILED,
    SessionStatus.WAITING_INPUT,
    SessionStatus.RUNNING,
    SessionStatus.QUEUED,
    SessionStatus.READY,
    SessionStatus.STOPPED,
    SessionStatus.SUCCESSFUL,
)
_OPENS_SCHEDULE = frozenset({RunStatus.FAILED, RunStatus.WAITING_INPUT})
NEWEST_SESSIONS = FIRINGS_PER_SCHEDULE * NARROW_WIDTH
NEWEST_WIDE_SESSIONS = FIRINGS_PER_SCHEDULE * MAX_REPOS_PER_BATCH

_SESSION_FIELDS = ("thread_id", "title", "last_active_at", "repo_id", "merge_request_iid", "parent_id")


@dataclass(frozen=True, slots=True)
class SessionRow:
    """A session as the sidebar lists it. ``last_active_at`` is the newest activity of the session or its jobs, and
    ``status`` its latest run's, blank when that run was stopped or never ran."""

    thread_id: str
    title: str
    status: str
    last_active_at: datetime
    active: bool
    repo_id: str
    extra_repo_ids: tuple[str, ...] = ()
    merge_request: dict[str, Any] | None = None
    can_archive: bool = False
    jobs: JobsFold | None = None

    @property
    def failed(self) -> bool:
        return self.status == RunStatus.FAILED

    @property
    def running(self) -> bool:
        """Whether a run of the session or a listed job is going, moving its activity with no refresh of the list."""
        return any(row.status == RunStatus.RUNNING for row in (self, *(self.jobs.rows if self.jobs else ())))

    @property
    def repo_ids(self) -> tuple[str, ...]:
        return (self.repo_id, *self.extra_repo_ids)

    @property
    def repositories(self) -> str:
        return ", ".join(self.repo_ids)


_JOB_STATES = {
    RunStatus.FAILED: COUNT_PHRASES[EnvelopeStatus.FAILED],
    RunStatus.WAITING_INPUT: COUNT_PHRASES[EnvelopeStatus.NEEDS_INPUT],
    RunStatus.RUNNING: COUNT_PHRASES[RUNNING.key],
    RunStatus.QUEUED: ngettext_lazy("%(count)d queued", "%(count)d queued", "count"),
}


@dataclass(frozen=True, slots=True)
class JobState:
    """How many jobs of a fold are in one state: ``text`` says it, ``tone`` is ``fail`` or blank."""

    text: str
    tone: str

    @classmethod
    def worst_of(cls, statuses: Iterable[str]) -> tuple[JobState, ...]:
        """The states jobs with ``statuses`` are in, worst first, up to ``JOB_STATES_LIMIT``; done is not one."""
        counts = Counter(RunStatus.QUEUED if status == RunStatus.READY else status for status in statuses)
        states = [
            cls(label % {"count": counts[status]}, "fail" if status == RunStatus.FAILED else "")
            for status, label in _JOB_STATES.items()
            if counts[status]
        ]
        return tuple(states[:JOB_STATES_LIMIT])


@dataclass(frozen=True, slots=True)
class JobsFold:
    """The jobs a session delegated. ``rows`` lists the newest, and the viewed one wherever it falls; ``count``,
    ``states`` and ``repositories`` cover them all. A job that was stopped or never ran counts as in no state."""

    count: int
    states: tuple[JobState, ...]
    rows: tuple[SessionRow, ...]
    repositories: frozenset[str]

    @property
    def starts_open(self) -> bool:
        return any(row.active for row in self.rows)

    @property
    def more(self) -> int:
        return self.count - len(self.rows)


@dataclass(frozen=True, slots=True)
class NeedsYouRow:
    """Something that needs the user, as the sidebar lists it. ``session`` is the row of the session it is about: none
    for a schedule, an account or a key, or when the session could not be read."""

    item: NeedsYouItem
    session: SessionRow | None = None
    active: bool = False


@dataclass(frozen=True, slots=True)
class NeedsYouGroup:
    """The first of what needs the user, and how much there is. ``failed`` means it could not be read."""

    rows: tuple[NeedsYouRow, ...] = ()
    total: int = 0
    failed: bool = False

    @property
    def more(self) -> int:
        return self.total - len(self.rows)

    @property
    def shows_sessions(self) -> bool:
        return any(row.item.thread_id for row in self.rows)


@dataclass(frozen=True, slots=True)
class FiringRow:
    batch_id: str
    fired_at: datetime
    status: str
    repo_count: int
    url: str
    active: bool


_SCHEDULE_STATE = Case(
    When(FAILING, then=Value("failing")),
    When(PAUSED, then=Value("paused")),
    When(FIRED_ONE_OFF, then=Value("fired")),
    default=Value(""),
)


@dataclass(frozen=True, slots=True)
class ScheduleState:
    """What a schedule's row says instead of its next run. ``tone`` is ``fail`` or blank, and ``status`` is the latest
    run's when the words are about it."""

    text: str
    tone: str = ""
    status: str = ""

    @classmethod
    def of(cls, schedule: Mapping[str, Any], latest: str) -> ScheduleState | None:
        """The first that applies to a row of ``Sidebar._schedules`` whose latest run's status is ``latest``."""
        if schedule["state"] == "failing":
            return cls(gettext("Can't run"), tone="fail")
        if latest in STATE_WORD_STATUSES:
            return cls(str(RunStatus(latest).label), status=latest)
        if schedule["state"] == "paused":
            return cls(gettext("Paused"))
        if schedule["state"] == "fired":
            return cls(ScheduleBoard.ran_text(schedule["last_run_at"] or schedule["run_at"]))
        return None


@dataclass(frozen=True, slots=True)
class ScheduleRow:
    """A schedule as the sidebar lists it. ``url`` is its page, or its list of runs for someone who may not open it."""

    pk: int
    name: str
    url: str
    active: bool
    state: ScheduleState | None
    next_run_at: datetime | None
    firings: tuple[FiringRow, ...]
    starts_open: bool
    all_runs_url: str


@dataclass(frozen=True, slots=True)
class SidebarLists:
    """The rows the sidebar shows; a session ``needs_you`` shows is not in ``sessions``.

    ``failed`` means the sessions and schedules could not be read, so their emptiness says nothing; ``needs_you`` says
    so for itself.
    """

    needs_you: NeedsYouGroup = NeedsYouGroup()
    sessions: tuple[SessionRow, ...] = ()
    has_more: bool = False
    schedules: tuple[ScheduleRow, ...] = ()
    limit: int = SESSIONS_PAGE
    failed: bool = False

    @property
    def shows_repositories(self) -> bool:
        """Whether the sessions and all their jobs, listed or not, are on more than one repository."""
        repositories = {repo_id for row in self.sessions for repo_id in row.repo_ids}
        repositories.update(*(row.jobs.repositories for row in self.sessions if row.jobs))
        return len(repositories) > 1

    @property
    def marks_a_row(self) -> bool:
        """Whether a row stands for what the page shows; when none does, the heading of its list has to."""
        sessions = (*self.sessions, *(row.session for row in self.needs_you.rows if row.session))
        jobs = (job for row in sessions if row.jobs for job in row.jobs.rows)
        firings = (firing for schedule in self.schedules for firing in schedule.firings)
        return any(row.active for row in (*self.needs_you.rows, *self.sessions, *jobs, *self.schedules, *firings))

    @property
    def next_limit(self) -> int | None:
        """The depth "Show more" asks for next, or ``None`` at the cap, where it links to the sessions page instead."""
        return min(self.limit + SESSIONS_PAGE, SESSIONS_MAX) if self.limit < SESSIONS_MAX else None


@dataclass(slots=True)
class _Firing:
    """One dispatch of a schedule, gathered from the rows of the sessions it started."""

    batch_id: Any
    fired_at: datetime
    statuses: dict[str, str] = field(default_factory=dict)

    def add(self, thread_id: str, status: str, created_at: datetime) -> None:
        self.statuses[thread_id] = status
        self.fired_at = min(self.fired_at, created_at)

    def row(self, viewing: str) -> FiringRow:
        if len(self.statuses) == 1:
            url = reverse("session_detail", kwargs={"thread_id": next(iter(self.statuses))})
        else:
            url = reverse("session_list") + f"?batch={self.batch_id}"
        statuses = set(self.statuses.values())
        return FiringRow(
            batch_id=str(self.batch_id),
            fired_at=self.fired_at,
            status=next((status for status in WORST_FIRST if status in statuses), ""),
            repo_count=len(self.statuses),
            url=url,
            active=viewing in self.statuses,
        )


class Sidebar:
    """The sidebar's lists for ``user``, marking ``viewing``, the session their page shows, wherever it falls, or
    ``viewing_schedule``, the schedule it shows.

    ``needs_you`` is what needs them, in order, or None when it could not be read.
    """

    def __init__(
        self,
        user: User,
        *,
        viewing: str = "",
        viewing_schedule: int | None = None,
        needs_you: Sequence[NeedsYouItem] | None = (),
        now: datetime | None = None,
    ) -> None:
        self.user = user
        self.viewing = viewing
        self.viewing_schedule = viewing_schedule
        self.needs_you = needs_you
        self.now = now or timezone.now()

    @classmethod
    def for_request(cls, request, *, viewing: str = "", viewing_schedule: int | None = None) -> Sidebar:
        """The sidebar of the request's user, over the page's one read of what needs them, which logs its failure."""
        try:
            needs_you = NeedsYou.of_request(request)
        except DatabaseError:
            needs_you = None
        return cls(request.user, viewing=viewing, viewing_schedule=viewing_schedule, needs_you=needs_you)

    def lists(self, *, limit: int = SESSIONS_PAGE) -> SidebarLists:
        """Every list, with ``limit`` sessions clamped to between one page and ``SESSIONS_MAX``."""
        limit = min(max(limit, SESSIONS_PAGE), SESSIONS_MAX)
        rows, has_more = self.session_rows(limit=limit)
        grouped = {row.thread_id: row for row in rows if row.thread_id in self._grouped_ids}
        return SidebarLists(
            needs_you=self.needs_you_group(grouped),
            sessions=tuple(row for row in rows if row.thread_id not in grouped),
            has_more=has_more,
            schedules=self.schedule_rows(),
            limit=limit,
        )

    def lists_unreadable(self) -> SidebarLists:
        """What the sidebar shows when ``lists`` fails: what needs the user, which was read before it."""
        return SidebarLists(needs_you=self.needs_you_group({}), failed=True)

    def needs_you_group(self, sessions: Mapping[str, SessionRow]) -> NeedsYouGroup:
        """The Needs you group, each item with its row in ``sessions``, keyed by thread id."""
        if self.needs_you is None:
            return NeedsYouGroup(failed=True)
        rows = (
            NeedsYouRow(
                item=item,
                session=sessions.get(item.thread_id),
                active=bool(item.thread_id) and item.thread_id == self.viewing,
            )
            for item in self.needs_you[:NEEDS_YOU_LIMIT]
        )
        return NeedsYouGroup(rows=tuple(rows), total=len(self.needs_you))

    @cached_property
    def _grouped_ids(self) -> frozenset[str]:
        """The sessions the Needs you group shows."""
        return frozenset(item.thread_id for item in (self.needs_you or ())[:NEEDS_YOU_LIMIT] if item.thread_id)

    @cached_property
    def _subscribes(self) -> bool:
        """Whether the user subscribes to a service account's repository; most don't, and knowing so spares each query
        the costliest part of its ownership check."""
        return ServiceAccountRepository.objects.on_platform().filter(subscribers=self.user).exists()

    def session_rows(self, *, limit: int = SESSIONS_PAGE) -> tuple[tuple[SessionRow, ...], bool]:
        """The user's own sessions outside any schedule, each with its jobs, and whether more follow.

        Newest activity first, a job's counting for the session that started it. The session being viewed, or the one
        that started the job being viewed, is appended when it falls outside the page. The sessions the Needs you group
        shows come before them all and take no place on the page.
        """
        grouped = self._grouped_sessions()
        sessions, has_more = self._starting_sessions(limit)
        added = self._viewed_session(self._grouped_ids | {session.thread_id for session in sessions})
        prefetch_related_objects(
            [*grouped, *sessions, *added], Prefetch("delegated_sessions", self._own_jobs(), to_attr="own_jobs")
        )
        sessions.sort(key=self._newest_activity, reverse=True)
        outside = [session for session in sessions[limit:] if self._holds_viewed(session)]
        sessions = [*grouped, *sessions[:limit], *outside, *added]
        jobs = [job for session in sessions for job in self._jobs_of(session)]
        extras = SessionRepository.objects.only("session_id", "repo_id")
        prefetch_related_objects([*sessions, *jobs], Prefetch("extra_repositories", extras))
        shown = [*sessions, *(job for session in sessions for job in self._listed_jobs(session))]
        attach_merge_request_states(shown)
        runnable = runnable_repo_ids(self.user, {session.repo_id for session in shown}) if shown else set()
        return tuple(self._session_row(session, runnable) for session in sessions), has_more

    def schedule_rows(self) -> tuple[ScheduleRow, ...]:
        """The schedules the user owns or subscribes to that are enabled or fired lately, each with its newest firings.

        A firing is one dispatch: the sessions its schedule runs share a ``batch_id``.
        """
        schedules = self._schedules()
        if not schedules:
            return ()
        firings = self._firings(schedules)
        return tuple(self._schedule_row(schedule, firings.get(schedule["pk"], [])) for schedule in schedules)

    def _grouped_sessions(self) -> list[Session]:
        """The sessions the Needs you group shows, a schedule's among them, read by id alone: ``NeedsYou`` decided that
        the user hears them."""
        if not self._grouped_ids:
            return []
        return list(self._as_rows(Session.objects.filter(pk__in=self._grouped_ids).with_session_status()))

    def _own_sessions(self) -> QuerySet[Session]:
        own = Session.objects.listed_for(self.user, mine=True, subscribes=self._subscribes)
        return self._as_rows(own.filter(scheduled_job__isnull=True))

    def _own_jobs(self) -> QuerySet[Session]:
        """Not ``listed_for``: no job is a CI-watch placeholder, and its check costs Postgres a scan."""
        jobs = Session.objects.owned_by(self.user, subscribes=self._subscribes)
        unarchived = jobs.filter(parent__isnull=False, archived_at__isnull=True, scheduled_job__isnull=True)
        return self._as_rows(unarchived.with_session_status())

    @staticmethod
    def _as_rows(sessions: QuerySet[Session]) -> QuerySet[Session]:
        """What ``_session_row`` reads of ``sessions``, newest first."""
        return (
            sessions
            .only(*_SESSION_FIELDS)
            .with_linked_merge_request()  # ty: ignore[missing-attribute]
            .order_by("-last_active_at")
        )

    def _starting_sessions(self, limit: int) -> tuple[list[Session], bool]:
        """The sessions that can be among the ``limit`` with the newest activity, and whether more than ``limit`` exist.

        The newest by their own activity, and those a newer job lifts above the last of them. Sorting by a subquery on
        the jobs instead reads every session: it took 2.8s at 5,000.
        """
        own = self._own_sessions().filter(parent__isnull=True).exclude(pk__in=self._grouped_ids)
        sessions = list(own[: limit + 1])
        if len(sessions) <= limit:
            return sessions, False
        lifting = self._own_jobs().filter(last_active_at__gt=sessions[-1].last_active_at).order_by()
        held = self._grouped_ids | {session.thread_id for session in sessions}
        lifted = set(lifting.values_list("parent_id", flat=True)) - held
        if lifted:
            sessions += own.filter(pk__in=lifted)
        return sessions, True

    def _viewed_session(self, held: frozenset[str]) -> list[Session]:
        """The session to add to ``held`` for the viewed one to show: the one that started it when it can be listed,
        else itself; none when it already shows or isn't the user's."""
        if not self.viewing or self.viewing in held:
            return []
        own = self._own_sessions()
        viewed = own.filter(pk=self.viewing).first()
        if viewed is None or viewed.parent_id in held:
            return []
        start = own.filter(pk=viewed.parent_id).first() if viewed.parent_id else None
        return [start or viewed]

    @staticmethod
    def _jobs_of(session: Session) -> list[Any]:
        """The jobs ``session_rows`` read for ``session``, newest first; it reads none for a job."""
        return getattr(session, "own_jobs", [])

    def _newest_activity(self, session: Session) -> datetime:
        return max(row.last_active_at for row in (session, *self._jobs_of(session)[:1]))

    def _holds_viewed(self, session: Session) -> bool:
        return any(row.thread_id == self.viewing for row in (session, *self._jobs_of(session)))

    def _listed_jobs(self, session: Session) -> list[Session]:
        """The newest ``JOBS_LIMIT`` jobs of ``session``, then the viewed one when it is older."""
        jobs = self._jobs_of(session)
        return [*jobs[:JOBS_LIMIT], *(job for job in jobs[JOBS_LIMIT:] if job.thread_id == self.viewing)]

    def _session_row(self, session: Session, runnable: set[str]) -> SessionRow:
        return SessionRow(
            thread_id=session.thread_id,
            title=session.title,
            status=self._status(session),
            last_active_at=self._newest_activity(session),
            active=session.thread_id == self.viewing,
            repo_id=session.repo_id,
            extra_repo_ids=self._extra_repo_ids(session),
            merge_request=session_merge_request(session),
            can_archive=session.repo_id in runnable,
            jobs=self._jobs_fold(session, runnable),
        )

    @staticmethod
    def _status(session: Any) -> str:
        return "" if session.session_status == SessionStatus.STOPPED else session.session_status or ""

    def _jobs_fold(self, session: Session, runnable: set[str]) -> JobsFold | None:
        jobs = self._jobs_of(session)
        if not jobs:
            return None
        return JobsFold(
            count=len(jobs),
            states=JobState.worst_of(self._status(job) for job in jobs),
            rows=tuple(self._session_row(job, runnable) for job in self._listed_jobs(session)),
            repositories=frozenset(repo_id for job in jobs for repo_id in (job.repo_id, *self._extra_repo_ids(job))),
        )

    @staticmethod
    def _extra_repo_ids(session: Session) -> tuple[str, ...]:
        return tuple(extra.repo_id for extra in session.extra_repositories.all())  # ty: ignore[missing-attribute]

    def _schedules(self) -> list[dict[str, Any]]:
        newest = Session.objects.filter(scheduled_job=OuterRef("pk"), archived_at__isnull=True).order_by("-created_at")
        schedules = (
            ScheduledJob.objects
            .followed_by(self.user)
            .current(since=self.now - FIRED_WITHIN)
            .annotate(
                newest_sessions_since=ScheduleBoard.newest_sessions_since(
                    newest, narrow=NEWEST_SESSIONS, wide=NEWEST_WIDE_SESSIONS
                ),
                state=_SCHEDULE_STATE,
                opens_page=Exists(ScheduledJob.objects.by_owner(self.user).filter(pk=OuterRef("pk"))),
            )
        )
        fields = ["pk", "opens_page", "name", "state", "next_run_at", "last_run_at", "run_at", "newest_sessions_since"]
        if self.viewing:
            viewed = Run.objects.filter(
                session_id=self.viewing,
                session__scheduled_job=OuterRef("pk"),
                trigger_type=SessionOrigin.SCHEDULE,
                batch_id__isnull=False,
            )
            schedules = schedules.annotate(viewed_batch=Subquery(viewed.values("batch_id")[:1]))
            fields.append("viewed_batch")
        ordered = schedules.order_by(
            F("next_run_at").asc(nulls_last=True), F("last_run_at").desc(nulls_last=True), "pk"
        )
        return list(ordered.values(*fields)[:SCHEDULES_LIMIT])

    def _firings(self, schedules: list[dict[str, Any]]) -> dict[int, list[_Firing]]:
        """Each schedule's newest firings, newest first, then the one holding the viewed session wherever it falls.

        A firing starts one session per repository, so each schedule's newest sessions, as many as
        :meth:`ScheduleBoard.newest_sessions_since` sizes for its width, reach its newest firings; they are picked from
        those alone, so the cost stays flat as history grows, then read whole.
        """
        picked = self._newest_batches(schedules)
        newest = [batch_id for batch_ids in picked.values() for batch_id in batch_ids]
        viewed_schedule, viewed_batch = next(
            ((schedule["pk"], schedule["viewed_batch"]) for schedule in schedules if schedule.get("viewed_batch")),
            (None, None),
        )
        if viewed_batch in newest:
            viewed_batch = None
        read = self._gather([*newest, viewed_batch] if viewed_batch else newest)
        firings = {
            schedule_id: sorted(
                (read[batch_id] for batch_id in batch_ids if batch_id in read), key=attrgetter("fired_at"), reverse=True
            )
            for schedule_id, batch_ids in picked.items()
        }
        if viewed_schedule is not None and viewed_batch in read:
            firings.setdefault(viewed_schedule, []).append(read[viewed_batch])
        return firings

    @staticmethod
    def _newest_sessions_of(schedule: dict[str, Any]) -> Q:
        newest = Q(scheduled_job_id=schedule["pk"])
        since = schedule["newest_sessions_since"]
        return newest & Q(created_at__gte=since) if since is not None else newest

    def _newest_batches(self, schedules: list[dict[str, Any]]) -> dict[int, list[Any]]:
        """The ``batch_id`` of each schedule's newest firings among its newest sessions, newest first.

        Each session's batch is a lookup of its own, not a join, which Postgres would serve by reading every run.
        """
        batch = Run.objects.filter(
            session=OuterRef("pk"), trigger_type=SessionOrigin.SCHEDULE, batch_id__isnull=False
        ).order_by("created_at")
        rows = (
            Session.objects
            .owned_by(self.user, subscribes=self._subscribes)
            .filter(
                reduce(or_, (self._newest_sessions_of(schedule) for schedule in schedules)), archived_at__isnull=True
            )
            .order_by()
            .annotate(schedule_batch=Subquery(batch.values("batch_id")[:1]))
            .values_list("scheduled_job_id", "schedule_batch", "created_at")
        )
        fired: dict[int, dict[Any, datetime]] = defaultdict(dict)
        for schedule_id, batch_id, created_at in rows:
            if batch_id is not None:
                fired[schedule_id][batch_id] = min(created_at, fired[schedule_id].get(batch_id, created_at))
        return {
            schedule_id: sorted(batches, key=batches.__getitem__, reverse=True)[:FIRINGS_PER_SCHEDULE]
            for schedule_id, batches in fired.items()
        }

    def _gather(self, batch_ids: list[Any]) -> dict[Any, _Firing]:
        """The firings ``batch_ids`` name, whole, from the user's unarchived sessions.

        Not ``listed_for``: no schedule session is a CI-watch placeholder, and its check costs Postgres a scan here.
        """
        rows = (
            Session.objects
            .owned_by(self.user, subscribes=self._subscribes)
            .filter(archived_at__isnull=True)
            .with_session_status()
            .filter(runs__batch_id__in=batch_ids, runs__trigger_type=SessionOrigin.SCHEDULE)
            .order_by()
            .values_list("runs__batch_id", "runs__created_at", "thread_id", "session_status")
        )
        firings: dict[Any, _Firing] = {}
        for batch_id, created_at, thread_id, status in rows:
            firing = firings.setdefault(batch_id, _Firing(batch_id, created_at))
            firing.add(thread_id, status or "", created_at)
        return firings

    def _schedule_row(self, schedule: dict[str, Any], firings: list[_Firing]) -> ScheduleRow:
        rows = tuple(firing.row(self.viewing) for firing in firings)
        latest = rows[0].status if rows else ""
        all_runs_url = reverse("session_list") + f"?schedule={schedule['pk']}"
        return ScheduleRow(
            pk=schedule["pk"],
            name=schedule["name"],
            url=reverse("schedule_detail", args=[schedule["pk"]]) if schedule["opens_page"] else all_runs_url,
            active=schedule["pk"] == self.viewing_schedule,
            state=ScheduleState.of(schedule, latest),
            next_run_at=schedule["next_run_at"],
            firings=rows,
            starts_open=latest in _OPENS_SCHEDULE or any(row.active for row in rows),
            all_runs_url=all_runs_url,
        )
