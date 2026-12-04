"""Needs you: what is waiting on a user, derived from the state of their sessions and schedules.

Home's panel, the sidebar badge and the notifications page all read it, so they show the same list and number.
"""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple

from django.db.models import Case, F, IntegerField, OuterRef, Q, QuerySet, Subquery, Value, When
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _

from sessions.filters import SCOPE_MINE
from sessions.models import InboxEvent, QuietReason, Run, RunStatus, Session, SessionOrigin
from sessions.pipeline_watch.store import gave_up

from notifications.choices import EnvelopeStatus
from notifications.outcomes import CANT_RUN, CI_STILL_FAILING, ENVELOPE_OUTCOMES, PAUSED, Outcome
from schedules.models import ScheduledJob

if TYPE_CHECKING:
    from accounts.models import User


INBOX_LIMIT = 8
# Each item stays until a newer run supersedes it, but findings and a given-up CI watch leave after 7 days and a
# failure 14 days after it finished; a question leaves only at INBOX_MAX_AGE, a schedule when it can run again.
INBOX_FINDINGS_WINDOW = timedelta(days=7)
INBOX_FAILED_WINDOW = timedelta(days=14)
INBOX_MAX_AGE = timedelta(days=90)
# Findings of anything else (schedules, webhooks, delegation) are updates, not something waiting on you.
STARTED_BY_YOU: frozenset[str] = frozenset({SessionOrigin.UI_JOB, SessionOrigin.API_JOB, SessionOrigin.MCP_JOB})

# Not EnvelopeStatus.worst_first(): a question blocks a run and takes seconds to answer, so it leads the inbox.
_INBOX_RANKS: tuple[tuple[str, ...], ...] = (
    (EnvelopeStatus.NEEDS_INPUT,),
    (EnvelopeStatus.FAILED, CI_STILL_FAILING.key, CANT_RUN.key, PAUSED.key),
    (EnvelopeStatus.FOUND_ISSUES,),
    (EnvelopeStatus.NEEDS_ATTENTION,),
)
_SEVERITY: dict[str, int] = {key: rank for rank, keys in enumerate(_INBOX_RANKS) for key in keys}
_OUTCOMES_BY_KEY = {
    outcome.key: outcome for outcome in (*ENVELOPE_OUTCOMES.values(), CI_STILL_FAILING, CANT_RUN, PAUSED)
}


class InboxItem(NamedTuple):
    outcome: Outcome
    title: str
    detail: str
    url: str
    at: datetime | None

    @property
    def severity(self) -> int:
        return _SEVERITY[self.outcome.key]


def _inbox_rules(now: datetime) -> list[tuple[Q, Outcome]]:
    """Each way a run of yours can leave you something to do, in inbox order, so the first match is the one shown."""
    since = now - INBOX_FINDINGS_WINDOW
    failed_since = now - INBOX_FAILED_WINDOW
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
            for status in (EnvelopeStatus.FOUND_ISSUES, EnvelopeStatus.NEEDS_ATTENTION)
        ),
    ]
    return sorted(rules, key=lambda rule: _SEVERITY[rule[1].key])


def _runs_needing(user: User, rules: list[tuple[Q, Outcome]]) -> QuerySet[Run]:
    """The user's runs that are the newest in their session and left them something to do."""
    return (
        Run.objects
        .started_by(user)
        .filter(
            session__archived_at__isnull=True,
            session__parent__isnull=True,
            session__last_active_at__gte=timezone.now() - INBOX_MAX_AGE,
        )
        .latest_in_session()
        .with_retried(user)
        .annotate(inbox_outcome=Case(*(When(q, then=Value(outcome.key)) for q, outcome in rules), default=None))
        .filter(inbox_outcome__isnull=False)
    )


def _paused_sessions(user: User, runs: QuerySet[Run]) -> QuerySet[Session]:
    """The user's sessions the run limit blocked since a person last ran them, but for those ``runs`` already list."""
    person_runs = (
        Run.objects
        .filter(session=OuterRef("pk"))
        .exclude(status=RunStatus.QUEUED)
        .with_daiv_started()
        .filter(daiv_started=False)
        .order_by("-created_at")
    )
    blocked = InboxEvent.objects.filter(session=OuterRef("pk"), reason=QuietReason.RUN_LIMIT).order_by("-created_at")
    return (
        Session.objects
        .filter(
            user=user, archived_at__isnull=True, parent__isnull=True, last_active_at__gte=timezone.now() - INBOX_MAX_AGE
        )
        .exclude(pk__in=runs.values("session_id"))
        .annotate(
            last_person_run_at=Subquery(person_runs.values("created_at")[:1]),
            paused_at=Subquery(blocked.values("created_at")[:1]),
        )
        .filter(paused_at__isnull=False)
        .filter(Q(last_person_run_at__isnull=True) | Q(paused_at__gt=F("last_person_run_at")))
    )


def _failing_schedules(user: User) -> QuerySet[ScheduledJob]:
    return ScheduledJob.objects.filter(user=user).failing()


def needs_you_items(user: User) -> list[InboxItem]:
    """Everything waiting on ``user``, questions first, newest first within a rank."""
    rules = _inbox_rules(timezone.now())
    runs = _runs_needing(user, rules)
    run_rows = (
        runs
        .annotate(
            inbox_rank=Case(
                *(When(q, then=Value(_SEVERITY[outcome.key])) for q, outcome in rules), output_field=IntegerField()
            )
        )
        .order_by("inbox_rank", "-session__last_active_at")
        .values("inbox_outcome", "session_id", "session__title", "session__repo_id", "session__last_active_at")
    )
    items = [
        _session_item(
            _OUTCOMES_BY_KEY[run["inbox_outcome"]],
            run["session_id"],
            run["session__title"],
            run["session__repo_id"],
            run["session__last_active_at"],
        )
        for run in run_rows
    ]
    items += [
        _session_item(PAUSED, row["thread_id"], row["title"], row["repo_id"], row["paused_at"])
        for row in _paused_sessions(user, runs).values("thread_id", "title", "repo_id", "paused_at")
    ]
    items += [
        InboxItem(
            outcome=CANT_RUN,
            title=schedule.name,
            detail=schedule.dispatch_error_message,
            url=reverse("schedule_update", kwargs={"pk": schedule.pk}),
            at=schedule.failing_since,
        )
        for schedule in _failing_schedules(user)
    ]
    items.sort(key=lambda item: (item.severity, -(item.at.timestamp() if item.at else 0)))
    return items


def _session_item(outcome: Outcome, thread_id: str, title: str, repo_id: str, at: datetime | None) -> InboxItem:
    return InboxItem(
        outcome=outcome,
        title=title or repo_id,
        detail=repo_id if title else "",
        url=reverse("session_detail", kwargs={"thread_id": thread_id}),
        at=at,
    )


def needs_you_count(user: User) -> int:
    """How many items :func:`needs_you_items` would list, without building them."""
    runs = _runs_needing(user, _inbox_rules(timezone.now()))
    return runs.count() + _paused_sessions(user, runs).count() + _failing_schedules(user).count()


def home_inbox(user: User) -> dict:
    """Home's Needs you panel: the first items, how many there are, and links to the full lists behind them."""
    items = needs_you_items(user)
    outcomes = {item.outcome.key for item in items}
    session_list = reverse("session_list")
    see_all_links = [
        {"label": label, "url": f"{session_list}?{urlencode({'scope': SCOPE_MINE, 'status': status})}"}
        for label, status, key in (
            (_("All your failed sessions"), RunStatus.FAILED, EnvelopeStatus.FAILED),
            (_("All needing your input"), RunStatus.WAITING_INPUT, EnvelopeStatus.NEEDS_INPUT),
        )
        if key in outcomes
    ]
    if CANT_RUN.key in outcomes:
        see_all_links.append({"label": _("Your schedules"), "url": reverse("schedule_list")})
    return {"items": items[:INBOX_LIMIT], "total": len(items), "see_all": see_all_links}
