"""Needs you: what is waiting on a user, derived from the state of their sessions and schedules.

Home's panel, the sidebar badge and the notifications page all read it, so they show the same list and number.
"""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple

from django.db.models import Case, F, IntegerField, OuterRef, Q, QuerySet, Subquery, Value, When
from django.urls import reverse
from django.utils import timezone

from sessions.models import InboxEvent, QuietReason, Run, RunStatus, Session, SessionOrigin
from sessions.pipeline_watch.store import gave_up

from notifications.choices import EnvelopeStatus
from notifications.outcomes import CANT_RUN, CI_STILL_FAILING, ENVELOPE_OUTCOMES, PAUSED, Outcome
from schedules.models import ScheduledJob

if TYPE_CHECKING:
    from collections.abc import Collection

    from accounts.models import User

# Each item stays until a newer run supersedes it, but findings and a given-up CI watch leave after 7 days and a
# failure 14 days after it finished; a question leaves only at MAX_AGE, a schedule when it can run again.
FINDINGS_WINDOW = timedelta(days=7)
FAILED_WINDOW = timedelta(days=14)
MAX_AGE = timedelta(days=90)
# Findings of anything else (schedules, webhooks, delegation) are updates, not something waiting on you.
STARTED_BY_YOU: frozenset[str] = frozenset({SessionOrigin.UI_JOB, SessionOrigin.API_JOB, SessionOrigin.MCP_JOB})
_FINDINGS = (EnvelopeStatus.FOUND_ISSUES, EnvelopeStatus.NEEDS_ATTENTION)

# Not EnvelopeStatus.worst_first(): a question blocks a run and takes seconds to answer, so it leads the list.
_RANKS: tuple[tuple[str, ...], ...] = (
    (EnvelopeStatus.NEEDS_INPUT,),
    (EnvelopeStatus.FAILED, CI_STILL_FAILING.key, CANT_RUN.key, PAUSED.key),
    (EnvelopeStatus.FOUND_ISSUES,),
    (EnvelopeStatus.NEEDS_ATTENTION,),
)
_SEVERITY: dict[str, int] = {key: rank for rank, keys in enumerate(_RANKS) for key in keys}
_OUTCOMES_BY_KEY = {
    outcome.key: outcome for outcome in (*ENVELOPE_OUTCOMES.values(), CI_STILL_FAILING, CANT_RUN, PAUSED)
}


class NeedsYouItem(NamedTuple):
    outcome: Outcome
    title: str
    detail: str
    url: str
    at: datetime | None

    @property
    def severity(self) -> int:
        return _SEVERITY[self.outcome.key]


class NeedsYou:
    """What is waiting on ``user`` now: their runs that are the newest in their session and left them something to do,
    their paused sessions and their failing schedules."""

    def __init__(self, user: User):
        self.user = user
        now = timezone.now()
        self._active_since = now - MAX_AGE
        self._rules = self._rules_at(now)

    @staticmethod
    def lists_envelope(trigger_type: str, status: str) -> bool:
        """Whether classifying a run of ``trigger_type`` as ``status`` can put it in its starter's Needs you."""
        return status in _FINDINGS and trigger_type in STARTED_BY_YOU

    def items(self) -> list[NeedsYouItem]:
        """Everything waiting, questions first, newest first within a rank."""
        run_rows = list(
            self
            ._runs()
            .annotate(
                needs_you_rank=Case(
                    *(When(q, then=Value(_SEVERITY[outcome.key])) for q, outcome in self._rules),
                    output_field=IntegerField(),
                )
            )
            .order_by("needs_you_rank", "-session__last_active_at")
            .values("needs_you_outcome", "session_id", "session__title", "session__repo_id", "session__last_active_at")
        )
        items = [
            self._session_item(
                _OUTCOMES_BY_KEY[run["needs_you_outcome"]],
                run["session_id"],
                run["session__title"],
                run["session__repo_id"],
                run["session__last_active_at"],
            )
            for run in run_rows
        ]
        paused = self._paused_sessions(listed=[run["session_id"] for run in run_rows])
        items += [
            self._session_item(PAUSED, row["thread_id"], row["title"], row["repo_id"], row["paused_at"])
            for row in paused.values("thread_id", "title", "repo_id", "paused_at")
        ]
        items += [
            NeedsYouItem(
                outcome=CANT_RUN,
                title=schedule.name,
                detail=schedule.dispatch_error_message,
                url=reverse("schedule_detail", kwargs={"pk": schedule.pk}),
                at=schedule.failing_since,
            )
            for schedule in self._failing_schedules()
        ]
        items.sort(key=lambda item: (item.severity, -(item.at.timestamp() if item.at else 0)))
        return items

    def count(self) -> int:
        """How many items :meth:`items` would list, without building them."""
        listed = list(self._runs().values_list("session_id", flat=True))
        return len(listed) + self._paused_sessions(listed=listed).count() + self._failing_schedules().count()

    @staticmethod
    def _rules_at(now: datetime) -> list[tuple[Q, Outcome]]:
        """Each way a run of yours can leave you something to do, in rank order, so the first match is the one shown."""
        since = now - FINDINGS_WINDOW
        failed_since = now - FAILED_WINDOW
        rules = [
            (Q(status=RunStatus.WAITING_INPUT), ENVELOPE_OUTCOMES[EnvelopeStatus.NEEDS_INPUT]),
            (
                Q(status=RunStatus.FAILED, cancel_requested_at__isnull=True, retried=False)
                & (Q(finished_at__gte=failed_since) | Q(finished_at__isnull=True, created_at__gte=failed_since)),
                ENVELOPE_OUTCOMES[EnvelopeStatus.FAILED],
            ),
            (Q(gave_up(OuterRef("session"), since=since)), CI_STILL_FAILING),
            *(
                (
                    Q(envelope__status=status, finished_at__gte=since, trigger_type__in=STARTED_BY_YOU),
                    ENVELOPE_OUTCOMES[status],
                )
                for status in _FINDINGS
            ),
        ]
        return sorted(rules, key=lambda rule: _SEVERITY[rule[1].key])

    def _runs(self) -> QuerySet[Run]:
        """At most one run per session: its newest, when it is the user's and left them something to do."""
        return (
            Run.objects
            .started_by(self.user)
            .filter(
                session__archived_at__isnull=True,
                session__parent__isnull=True,
                session__last_active_at__gte=self._active_since,
            )
            .latest_in_session()
            .with_retried(self.user)
            .annotate(
                needs_you_outcome=Case(*(When(q, then=Value(outcome.key)) for q, outcome in self._rules), default=None)
            )
            .filter(needs_you_outcome__isnull=False)
        )

    def _paused_sessions(self, *, listed: Collection[str]) -> QuerySet[Session]:
        """The user's sessions the run limit blocked since a person last ran them, but for the ``listed`` ones."""
        person_runs = (
            Run.objects
            .filter(session=OuterRef("pk"))
            .exclude(status=RunStatus.QUEUED)
            .with_daiv_started()
            .filter(daiv_started=False)
            .order_by("-created_at")
        )
        blocked = InboxEvent.objects.filter(session=OuterRef("pk"), reason=QuietReason.RUN_LIMIT).order_by(
            "-created_at"
        )
        return (
            Session.objects
            .filter(
                user=self.user, archived_at__isnull=True, parent__isnull=True, last_active_at__gte=self._active_since
            )
            .exclude(pk__in=listed)
            .annotate(
                last_person_run_at=Subquery(person_runs.values("created_at")[:1]),
                paused_at=Subquery(blocked.values("created_at")[:1]),
            )
            .filter(paused_at__isnull=False)
            .filter(Q(last_person_run_at__isnull=True) | Q(paused_at__gt=F("last_person_run_at")))
        )

    def _failing_schedules(self) -> QuerySet[ScheduledJob]:
        return ScheduledJob.objects.filter(user=self.user).failing()

    @staticmethod
    def _session_item(outcome: Outcome, thread_id: str, title: str, repo_id: str, at: datetime | None) -> NeedsYouItem:
        return NeedsYouItem(
            outcome=outcome,
            title=title or repo_id,
            detail=repo_id if title else "",
            url=reverse("session_detail", kwargs={"thread_id": thread_id}),
            at=at,
        )
