"""Needs you: what is waiting on a user, derived from the state of their sessions and schedules.

Home's panel, the sidebar badge and the notifications page all read it, so they show the same list and number.

Who hears what: a person hears their own runs, paused sessions and failing schedules. A service account's runs and
paused sessions reach the people stored as the run's audience (:mod:`notifications.audience`) while they can view the
session, and every active admin while an ended run has none stored. Its waiting question is the exception: it stays with
the stored subscribers who still subscribe (``RunAudienceQuerySet.still_subscribing``), and reaches every active admin
while none does, read here each time so that it moves with the list and its subscribers. An active account's failing
schedules, the account itself while DAIV refuses its new jobs for its default model, and each of its unrevoked keys in
its last ``EXPIRES_SOON_DAYS`` days or past its expiry reach every active admin. A service account's own Needs you is
empty.
"""

from datetime import datetime, timedelta
from functools import cached_property
from typing import TYPE_CHECKING, NamedTuple

from django.db.models import BooleanField, Case, Exists, F, IntegerField, OuterRef, Q, QuerySet, Subquery, Value, When
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from sessions.models import InboxEvent, QuietReason, Run, RunStatus, Session, SessionOrigin
from sessions.pipeline_watch.store import gave_up

from accounts.managers import EXPIRES_SOON_DAYS
from accounts.models import APIKey, User
from notifications.choices import EnvelopeStatus
from notifications.models import RunAudience
from notifications.outcomes import (
    CANT_RUN,
    CI_STILL_FAILING,
    ENVELOPE_OUTCOMES,
    KEY_EXPIRED,
    KEY_EXPIRING,
    PAUSED,
    Outcome,
)
from schedules.models import ScheduledJob

if TYPE_CHECKING:
    from collections.abc import Collection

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
    (EnvelopeStatus.FAILED, CI_STILL_FAILING.key, CANT_RUN.key, PAUSED.key, KEY_EXPIRED.key),
    (EnvelopeStatus.FOUND_ISSUES, KEY_EXPIRING.key),
    (EnvelopeStatus.NEEDS_ATTENTION,),
)
_SEVERITY: dict[str, int] = {key: rank for rank, keys in enumerate(_RANKS) for key in keys}
_OUTCOMES_BY_KEY = {
    outcome.key: outcome for outcome in (*ENVELOPE_OUTCOMES.values(), CI_STILL_FAILING, CANT_RUN, PAUSED)
}


class Account(NamedTuple):
    """The service account an item comes from, as its glyph reads it."""

    name: str


class NeedsYouItem(NamedTuple):
    outcome: Outcome
    title: str
    detail: str
    url: str
    at: datetime | None
    account: Account | None = None
    as_admin: bool = False
    time: str = ""
    """A ready time phrase, shown in place of ``at``'s."""

    @property
    def severity(self) -> int:
        return _SEVERITY[self.outcome.key]


class NeedsYou:
    """What is waiting on ``user`` now: the runs that are the newest in their session and left them something to do,
    the paused sessions and the failing schedules they hear. ``as_admin`` marks an item a reader hears only because
    they are an admin: the admin fallback of a service account's run, a question of one that no subscriber holds, or a
    service account's schedule."""

    def __init__(self, user: User):
        self.user = user
        self.now = timezone.now()
        self._active_since = self.now - MAX_AGE
        self._rules = self._rules_at(self.now)
        self._is_active_admin = user.is_admin and user.is_active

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
            .values(
                "needs_you_outcome",
                "session_id",
                "session__title",
                "session__repo_id",
                "session__last_active_at",
                "account_name",
                "as_admin",
            )
        )
        items = [
            self._session_item(
                _OUTCOMES_BY_KEY[run["needs_you_outcome"]],
                run["session_id"],
                run["session__title"],
                run["session__repo_id"],
                run["session__last_active_at"],
                account_name=run["account_name"],
                as_admin=run["as_admin"],
            )
            for run in run_rows
        ]
        paused = self._paused_sessions(listed=[run["session_id"] for run in run_rows])
        items += [
            self._session_item(
                PAUSED,
                row["thread_id"],
                row["title"],
                row["repo_id"],
                row["paused_at"],
                account_name=row["account_name"],
                as_admin=row["as_admin"],
            )
            for row in paused.values("thread_id", "title", "repo_id", "paused_at", "account_name", "as_admin")
        ]
        items += [
            NeedsYouItem(
                outcome=CANT_RUN,
                title=schedule.name,
                detail=schedule.dispatch_error_message,
                url=reverse("schedule_detail", kwargs={"pk": schedule.pk}),
                at=schedule.failing_since,
                account=Account(schedule.user.name) if schedule.user.is_service_account else None,
                as_admin=schedule.user.is_service_account,
            )
            for schedule in self._failing_schedules().select_related("user")
        ]
        items += [
            NeedsYouItem(
                outcome=CANT_RUN,
                title=account.name,
                detail=_("Default model %(model)s is no longer available") % {"model": account.default_agent_model},
                url=reverse("service_account_detail", kwargs={"pk": account.pk}),
                at=account.default_model_failing_since,
                account=Account(account.name),
                time=_("since %(date)s")
                % {"date": date_format(timezone.localtime(account.default_model_failing_since), "M j, H:i")},
            )
            for account in self._cant_run_accounts()
        ]
        items += [self._key_item(key) for key in self._alerting_keys()]
        items.sort(key=lambda item: (item.severity, -(item.at.timestamp() if item.at else 0)))
        return items

    def count(self) -> int:
        """How many items :meth:`items` would list, without building them."""
        listed = list(self._runs().values_list("session_id", flat=True))
        return (
            len(listed)
            + self._paused_sessions(listed=listed).count()
            + self._failing_schedules().count()
            + len(self._cant_run_accounts())
            + self._alerting_keys().count()
        )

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

    @cached_property
    def _hears_accounts(self) -> bool:
        """Whether a service account's run can reach the user: an active admin, or someone a stored audience holds."""
        return self._is_active_admin or RunAudience.objects.filter(user=self.user).exists()

    @cached_property
    def _accounts(self) -> list[User]:
        """The service accounts the user may hear. Loaded rather than matched in a subquery, which would keep the
        query for paused sessions off the index on their user."""
        return list(User.objects.service_accounts().order_by("pk")) if self._hears_accounts else []

    @property
    def _own_pks(self) -> list[int]:
        """The user, unless they are a service account, which hears nothing."""
        return [] if self.user.is_service_account else [self.user.pk]

    @cached_property
    def _viewable_sessions(self) -> QuerySet[Session]:
        """The sessions the user may view, which a stored audience row needs. Built only for a reader some run's
        audience holds, as building it reads the DB."""
        return Session.objects.visible_to(self.user) if self._hears_accounts else Session.objects.none()

    def _heard(self, run_ref: str, *, session_ref: str, ended: Q) -> tuple[Q, Q]:
        """Whether the user hears the service account's run ``run_ref`` names, and whether as an admin: a member of its
        stored audience who can view its session, ``session_ref``, or, while the run is ``ended`` with none stored, an
        active admin, who views every session."""
        member = Exists(RunAudience.objects.filter(run=OuterRef(run_ref), user=self.user))
        fallback_member = Exists(RunAudience.objects.filter(run=OuterRef(run_ref), user=self.user, fallback=True))
        if not self._is_active_admin:
            viewable = Q(**{f"{session_ref}__in": self._viewable_sessions.values("pk")})
            return member & viewable, Q(fallback_member)
        unheard = ~Exists(RunAudience.objects.filter(run=OuterRef(run_ref))) & ended
        return member | unheard, fallback_member | unheard

    def _holds_question(self) -> tuple[Q, Q]:
        """Whether the user holds a service account's waiting question, and whether as an admin: a member of its run's
        stored audience who still subscribes and can view its session, or, while no member does, an active admin."""
        subscribing = RunAudience.objects.filter(run=OuterRef("pk")).still_subscribing()
        holder = Q(Exists(subscribing.filter(user=self.user)))
        unheld = ~Q(Exists(subscribing))
        if self._is_active_admin:
            return holder | unheld, unheld
        return holder & Q(session__in=self._viewable_sessions.values("pk")), unheld

    def _runs(self) -> QuerySet[Run]:
        """At most one run per session: its newest, when the user hears it and it left them something to do. A person
        hears their own runs; a service account's waiting question reaches whoever holds it now, and its other runs
        their stored audience, or every active admin once ended with none."""
        service_account = Q(user__in=User.objects.service_accounts())
        question = Q(status=RunStatus.WAITING_INPUT)
        holds, holds_as_admin = self._holds_question()
        hears, hears_as_admin = self._heard("pk", session_ref="session", ended=Q(status__in=RunStatus.terminal()))
        heard = (question & holds) | (~question & hears)
        as_admin = (question & holds_as_admin) | (~question & hears_as_admin)
        return (
            (Run.objects.started_by(self.user).exclude(service_account) | Run.objects.filter(service_account & heard))
            .filter(
                session__archived_at__isnull=True,
                session__parent__isnull=True,
                session__last_active_at__gte=self._active_since,
            )
            .latest_in_session()
            .with_retried(self.user)
            .annotate(
                needs_you_outcome=Case(*(When(q, then=Value(outcome.key)) for q, outcome in self._rules), default=None),
                account_name=Case(When(service_account, then=F("user__name")), default=None),
                as_admin=Case(When(service_account & as_admin, then=True), default=False, output_field=BooleanField()),
            )
            .filter(needs_you_outcome__isnull=False)
        )

    def _paused_sessions(self, *, listed: Collection[str]) -> QuerySet[Session]:
        """The sessions the run limit blocked since a person last ran them, but for the ``listed`` ones: the user's own,
        and a service account's they hear through its audience run (the newest ended run its account started)."""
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
        account_pks = [account.pk for account in self._accounts]
        service_account = Q(user__in=account_pks)
        # A session with no ended run of its account's has no audience run; every active admin hears it, as the
        # session's notices do.
        heard, as_admin = self._heard("audience_run_id", session_ref="pk", ended=Q())
        return (
            Session.objects
            .filter(user__in=[*self._own_pks, *account_pks])
            .filter(archived_at__isnull=True, parent__isnull=True, last_active_at__gte=self._active_since)
            .exclude(pk__in=listed)
            .annotate(
                audience_run_id=Subquery(Run.objects.ended_by_session_owner().values("pk")[:1]),
                last_person_run_at=Subquery(person_runs.values("created_at")[:1]),
                paused_at=Subquery(blocked.values("created_at")[:1]),
            )
            .filter(Q(user__in=self._own_pks) | heard)
            .filter(paused_at__isnull=False)
            .filter(Q(last_person_run_at__isnull=True) | Q(paused_at__gt=F("last_person_run_at")))
            .annotate(
                account_name=Case(When(service_account, then=F("user__name")), default=None),
                as_admin=Case(When(service_account & as_admin, then=True), default=False, output_field=BooleanField()),
            )
        )

    def _failing_schedules(self) -> QuerySet[ScheduledJob]:
        """The user's failing schedules, and every active service account's when the user is an active admin."""
        accounts = [account.pk for account in self._accounts if account.is_active] if self._is_active_admin else []
        return ScheduledJob.objects.filter(user__in=[*self._own_pks, *accounts]).failing()

    def _cant_run_accounts(self) -> list[User]:
        """The active service accounts whose default model DAIV refuses their new jobs for, for an active admin."""
        return [account for account in self._accounts if account.cant_run] if self._is_active_admin else []

    def _alerting_keys(self) -> QuerySet[APIKey]:
        """The active service accounts' unrevoked keys in their last days or past their expiry, for an active admin."""
        if not self._is_active_admin or not self._accounts:
            return APIKey.objects.none()
        return (
            APIKey.objects
            .alerting(self.now)
            .filter(user__is_active=True)
            .select_related("user")
            .order_by("expires_at", "pk")
        )

    def _key_item(self, key: APIKey) -> NeedsYouItem:
        """A key's item: "Key expiring" with the days the key row counts, or "Key expired" since its expiry."""
        assert key.expires_at is not None  # alerting() keeps only keys that expire
        params = {"key": key.name, "date": date_format(timezone.localtime(key.expires_at), "M j, Y")}
        account = key.user.name
        url = reverse("service_account_detail", kwargs={"pk": key.user_id}) + "#api-keys"
        days = key.days_until_expiry(self.now)
        if not days:
            return NeedsYouItem(
                outcome=KEY_EXPIRED,
                title=account,
                detail=_('API key "%(key)s" expired %(date)s') % params,
                url=url,
                at=key.expires_at,
                account=Account(account),
                time=_("since %(date)s") % params,
            )
        return NeedsYouItem(
            outcome=KEY_EXPIRING,
            title=account,
            detail=_('API key "%(key)s" expires %(date)s') % params,
            url=url,
            at=key.expires_at - timedelta(days=EXPIRES_SOON_DAYS),
            account=Account(account),
            time=ngettext("in %(days)d day", "in %(days)d days", days) % {"days": days},
        )

    @staticmethod
    def _session_item(
        outcome: Outcome,
        thread_id: str,
        title: str,
        repo_id: str,
        at: datetime | None,
        *,
        account_name: str | None = None,
        as_admin: bool = False,
    ) -> NeedsYouItem:
        return NeedsYouItem(
            outcome=outcome,
            title=title or repo_id,
            detail=repo_id if title else "",
            url=reverse("session_detail", kwargs={"thread_id": thread_id}),
            at=at,
            account=Account(account_name) if account_name is not None else None,
            as_admin=as_admin,
        )
