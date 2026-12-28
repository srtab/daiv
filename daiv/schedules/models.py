from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from datetime import time as dt_time
from typing import TYPE_CHECKING, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone
from django.utils.dates import WEEKDAYS, WEEKDAYS_ABBR
from django.utils.formats import date_format, time_format
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from croniter import croniter
from django_extensions.db.models import TimeStampedModel
from sessions.validators import validate_repo_list

from automation.picker.display import MODEL_NAME_MAX_LEN, display_model_name, display_thinking_level
from core.models import SiteConfiguration, ThinkingLevelChoices
from core.site_settings import site_settings

if TYPE_CHECKING:
    from collections.abc import Sequence

    from accounts.models import User

logger = logging.getLogger("daiv.schedules")


class Frequency(models.TextChoices):
    HOURLY = "hourly", _("Hourly")
    DAILY = "daily", _("Daily")
    WEEKDAYS = "weekdays", _("Weekdays")
    WEEKLY = "weekly", _("Weekly")
    CUSTOM = "custom", _("Custom")
    ONCE = "once", _("Once")


RUN_AT_GRACE = timedelta(seconds=60)


def _week_position(day: int) -> int:
    """Cron weekday ``day`` (0 = Sunday) as Python numbers it, Monday = 0."""
    return (day - 1) % 7


WEEKDAY_CHOICES: list[tuple[int, str]] = [(day, WEEKDAYS[_week_position(day)]) for day in (1, 2, 3, 4, 5, 6, 0)]  # ty: ignore[invalid-assignment]
ALL_WEEKDAYS = frozenset(range(7))
WORKING_WEEKDAYS = frozenset(range(1, 6))


def weekday_abbr(day: int) -> str:
    """The short name of cron weekday ``day`` (0 = Sunday)."""
    return str(WEEKDAYS_ABBR[_week_position(day)])


class Intent(models.TextChoices):
    """What a scheduled run is for, so the review console knows what "success" looks like.

    Values are the literal hyphenated strings shared with the envelope contract; do not
    normalize to underscores.
    """

    WATCH_FIND = "watch-find", _("Watch & find")
    DO_CHANGE = "do-change", _("Do & change")
    REPORT = "report", _("Report")

    @classmethod
    def finding_bearing(cls) -> frozenset[str]:
        """Intents whose runs may produce actionable findings (``report`` is excluded).

        Consumed by the Story 1.3 classifier to enforce that a ``report``-intent run
        never yields an actionable finding.
        """
        return frozenset({cls.WATCH_FIND, cls.DO_CHANGE})


class DispatchError(models.TextChoices):
    REPO_ACCESS_DENIED = "repo_access_denied", _("No repository access")
    DEFAULT_MODEL_UNUSABLE = "default_model_unusable", _("Owner's default model unavailable")
    UNEXPECTED = "unexpected", _("Unexpected error")


# The template→job copy set. ``ScheduledJob.DUPLICABLE_FIELDS`` is the job→job one, and is a
# superset: templates have no ``run_at`` or ``sandbox_environment`` column.
_TEMPLATE_SHARED_FIELDS = (
    "name",
    "prompt",
    "repos",
    "frequency",
    "cron_expression",
    "time",
    "days_of_week",
    "agent_model",
    "agent_thinking_level",
    "muted",
    "intent",
)


def _coerce_repos(repos, *, allow_empty: bool) -> list[dict]:
    """Validate a ``[{repo_id, ref}, ...]`` list and re-raise as a Django ``ValidationError``.

    With ``allow_empty=True`` an exactly-empty list is accepted; other malformed shapes
    (``None``, ``{}``, ``"x"``, ...) still flow through ``validate_repo_list`` so callers
    get a clear error instead of a silent reset to ``[]``.
    """
    if repos == [] and allow_empty:
        return []
    try:
        return validate_repo_list(repos)
    except ValueError as err:
        raise ValidationError({"repos": str(err)}) from err


class _RepoListMixin:
    """Checks ``repos`` in ``clean_fields``, so a form whose own field already refused the list, and so excludes it,
    does not get the same message twice."""

    repos_may_be_empty = False

    def clean_fields(self, exclude=None) -> None:
        errors = {}
        try:
            super().clean_fields(exclude=exclude)  # ty: ignore[missing-attribute]
        except ValidationError as err:
            errors = err.update_error_dict(errors)
        if "repos" not in (exclude or ()) and "repos" not in errors:
            try:
                self.repos = _coerce_repos(self.repos, allow_empty=self.repos_may_be_empty)
            except ValidationError as err:
                errors = err.update_error_dict(errors)
        if errors:
            raise ValidationError(errors)


def _validate_frequency_fields(
    *,
    frequency: Frequency,
    cron_expression: str,
    time: dt_time | None,
    require_run_at: bool,
    days_of_week: list[int],
    run_at: datetime | None = None,
) -> None:
    """Keep ``ScheduledJob`` and ``ScheduleTemplate`` clean-time rules in lockstep so values
    copied via ``ScheduleTemplate.to_schedule_kwargs()`` never produce a job the schedule rejects.

    ``require_run_at`` is set by ``ScheduledJob`` (which must store a date) and unset by
    ``ScheduleTemplate`` (which is a blueprint).
    """
    if frequency == Frequency.CUSTOM:
        if not cron_expression:
            raise ValidationError({"cron_expression": _("A cron expression is required for Custom frequency.")})
        if not croniter.is_valid(cron_expression):
            raise ValidationError({
                "cron_expression": _(
                    "Invalid cron expression. Use five space-separated fields: "
                    "minute hour day-of-month month day-of-week (e.g. '0 9 * * 1-5')."
                )
            })
    if frequency in (Frequency.DAILY, Frequency.WEEKDAYS, Frequency.WEEKLY) and not time:
        raise ValidationError({"time": _("Time is required for this frequency.")})
    if (
        not isinstance(days_of_week, list)
        or len(set(days_of_week)) != len(days_of_week)
        or any(type(day) is not int or not 0 <= day <= 6 for day in days_of_week)
    ):
        raise ValidationError({"days_of_week": _("Days must be distinct weekdays, 0 (Sunday) to 6 (Saturday).")})
    if frequency == Frequency.WEEKLY and not days_of_week:
        raise ValidationError({"days_of_week": _("Pick at least one day.")})
    if frequency == Frequency.ONCE:
        if require_run_at:
            if run_at is None:
                raise ValidationError({"run_at": _("Date and time is required for a one-off schedule.")})
            if run_at <= timezone.now() - RUN_AT_GRACE:
                raise ValidationError({"run_at": _("The scheduled time must be in the future.")})
    elif run_at is not None:
        raise ValidationError({"run_at": _("Date and time only applies to one-off schedules.")})


class _SummaryMixin:
    """The one-line cadence and repository summaries the template picker and the schedule list show."""

    frequency: str
    cron_expression: str
    time: dt_time | None
    days_of_week: list[int]
    repos: list[dict]

    @property
    def frequency_summary(self) -> str:
        if self.frequency == Frequency.HOURLY:
            return str(_("Every hour"))
        if self.frequency == Frequency.CUSTOM:
            return str(_("Custom: %(cron)s") % {"cron": self.cron_expression})
        if self.frequency == Frequency.ONCE:
            run_at = getattr(self, "run_at", None)
            if run_at is None:
                return str(_("Once (pick a date)"))
            return str(_("Once: %(when)s") % {"when": date_format(timezone.localtime(run_at), "SHORT_DATETIME_FORMAT")})
        if self.time is None:
            return str(Frequency(self.frequency).label)
        at = time_format(self.time)
        frequency = self.effective_frequency
        if frequency == Frequency.WEEKLY and self.days_of_week:
            return str(_("Weekly on %(days)s at %(time)s") % {"days": self.day_names, "time": at})
        return str(_("%(label)s at %(time)s") % {"label": frequency.label, "time": at})

    @property
    def effective_frequency(self) -> Frequency:
        """``frequency``, with a Weekly on every day or on Monday to Friday read as Daily or Weekdays."""
        if self.frequency == Frequency.WEEKLY:
            days = frozenset(self.days_of_week)
            if days == ALL_WEEKDAYS:
                return Frequency.DAILY
            if days == WORKING_WEEKDAYS:
                return Frequency.WEEKDAYS
        return Frequency(self.frequency)

    @property
    def day_names(self) -> str:
        """The Weekly days' short names, Monday first."""
        return ", ".join(weekday_abbr(day) for day in sorted(self.days_of_week, key=_week_position))

    @property
    def repos_summary(self) -> str:
        """The first repository and how many more follow ("Any repo" when empty)."""
        if not self.repos:
            return str(_("Any repo"))
        first = self.repos[0]
        label = first["repo_id"]
        if first.get("ref"):
            label = f"{label} @ {first['ref']}"
        extra = len(self.repos) - 1
        if extra:
            return str(_("%(label)s +%(extra)d more") % {"label": label, "extra": extra})
        return label


FAILING = models.Q(failing_since__isnull=False) & (models.Q(is_enabled=True) | models.Q(frequency=Frequency.ONCE))
FIRED_ONE_OFF = models.Q(frequency=Frequency.ONCE, run_count__gt=0)
ACTIVE = models.Q(is_enabled=True) & ~FAILING & ~FIRED_ONE_OFF
PAUSED = models.Q(is_enabled=False) & ~FAILING & ~FIRED_ONE_OFF
FINISHED = FIRED_ONE_OFF & ~FAILING


class ScheduledJobQuerySet(models.QuerySet["ScheduledJob"]):
    def failing(self) -> models.QuerySet[ScheduledJob]:
        """Schedules :attr:`ScheduledJob.is_failing` holds for."""
        return self.filter(FAILING)

    def followed_by(self, user: User) -> Self:
        """Schedules ``user`` owns or subscribes to, each once however many subscribers it has."""
        return self.filter(models.Q(user=user) | models.Q(pk__in=user.subscribed_schedules.values("pk")))  # ty: ignore[missing-attribute]

    def current(self, *, since: datetime) -> Self:
        """Enabled schedules, and disabled ones that last ran at or after ``since``."""
        return self.filter(models.Q(is_enabled=True) | models.Q(last_run_at__gte=since))

    def follow_time_zone(self, now: datetime | None = None) -> None:
        """Move the schedules that keep another zone's clock to the instance's time zone
        (:meth:`ScheduledJob.move_time_zone`).

        Each schedule records its zone, so it moves once however many saves, ``migrate`` runs and dispatcher passes
        call this. The site configuration's row is locked only when a schedule is to move, so a save in flight commits
        first and no schedule moves to the zone it is leaving.
        """
        now = now or timezone.now()
        config = SiteConfiguration.objects.filter(pk=1)
        current = site_settings.resolve("time_zone", config.first)
        if not self.exclude(time_zone__in=(current, "")).exists():
            return
        with transaction.atomic():
            current = site_settings.resolve("time_zone", config.select_for_update().first)
            zone = ZoneInfo(current)
            moved = 0
            for schedule in self.select_for_update().exclude(time_zone__in=(current, "")):
                try:
                    fields = schedule.move_time_zone(zone, now)
                except ValueError, ZoneInfoNotFoundError:
                    logger.exception(
                        "Could not move scheduled job pk=%d (%s) to the instance's time zone; its next run stays",
                        schedule.pk,
                        schedule.name,
                    )
                    schedule.time_zone = current
                    fields = ["time_zone"]
                schedule.save(update_fields=[*fields, "modified"])
                moved += 1
        logger.info("Moved %d schedules to the instance's time zone", moved)


class ScheduledJobManager(models.Manager.from_queryset(ScheduledJobQuerySet)):  # ty: ignore[unsupported-base]
    def by_owner(self, user: User) -> models.QuerySet[ScheduledJob]:
        """Return scheduled jobs visible to the given user.

        Admin users see all jobs; regular users see only their own.
        """
        if user.is_admin:
            return self.all()
        return self.filter(user=user)


class ScheduledJob(_SummaryMixin, _RepoListMixin, TimeStampedModel):
    """A user-defined schedule that runs the DAIV agent on its repositories, up to the hand-off limit when saved.

    Target repositories are stored in ``repos`` as ``[{"repo_id": str, "ref": str}, ...]``.
    Each dispatch fans out into one agent run per entry, correlated by ``last_run_batch_id``.
    """

    objects = ScheduledJobManager()

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="scheduled_jobs", verbose_name=_("user")
    )
    name = models.CharField(_("name"), max_length=200)
    prompt = models.TextField(_("prompt"), help_text=_("What the agent should do."))
    repos = models.JSONField(
        _("repositories"),
        help_text=_("List of {repo_id, ref} entries, up to the hand-off limit. Empty ref means the default branch."),
    )  # ty: ignore[invalid-assignment]
    frequency = models.CharField(_("frequency"), max_length=10, choices=Frequency.choices, default=Frequency.DAILY)  # ty: ignore[invalid-assignment]
    cron_expression = models.CharField(
        _("cron expression"),
        max_length=100,
        blank=True,
        default="",
        help_text=_("Required when frequency is Custom. Five-field cron expression."),
    )  # ty: ignore[invalid-assignment]
    time = models.TimeField(
        _("time"), null=True, blank=True, help_text=_("Time of day (used for Daily, Weekdays, and Weekly frequencies).")
    )  # ty: ignore[invalid-assignment]
    days_of_week = models.JSONField(
        _("days of week"),
        default=list,
        blank=True,
        help_text=_("Weekly only: cron weekdays to run on, 0 (Sunday) to 6 (Saturday)."),
    )  # ty: ignore[invalid-assignment]
    run_at = models.DateTimeField(
        _("run at"), null=True, blank=True, help_text=_("Specific date and time for one-off schedules.")
    )
    time_zone = models.CharField(
        _("time zone"),
        max_length=64,
        blank=True,
        default="",
        editable=False,
        help_text=_(
            "The IANA time zone whose clock this schedule's times keep when the instance's time zone changes; empty "
            "for a one-off set to an exact moment, which keeps that moment."
        ),
    )
    agent_model = models.CharField(_("agent model"), max_length=255, blank=True, default="")
    agent_thinking_level = models.CharField(
        _("agent thinking level"), max_length=20, blank=True, default="", choices=ThinkingLevelChoices.choices
    )
    mcp_overrides = models.JSONField(_("MCP overrides"), default=dict, blank=True)
    plugin_overrides = models.JSONField(_("plugin overrides"), default=dict, blank=True)
    is_enabled = models.BooleanField(_("enabled"), default=True)
    next_run_at = models.DateTimeField(_("next run at"), null=True, blank=True, db_index=True)
    last_run_at = models.DateTimeField(_("last run at"), null=True, blank=True)
    last_run_batch_id = models.UUIDField(_("last run batch ID"), null=True, blank=True)
    run_count = models.PositiveIntegerField(_("run count"), default=0)
    failing_since = models.DateTimeField(
        _("failing since"), null=True, blank=True, help_text=_("Start of the current streak of failed dispatches.")
    )
    dispatch_error = models.CharField(
        _("dispatch error"), max_length=32, choices=DispatchError.choices, blank=True, default=""
    )
    dispatch_error_repo_ids = models.JSONField(_("dispatch error repositories"), default=list, blank=True)
    dispatch_error_model = models.CharField(_("dispatch error model"), max_length=255, blank=True, default="")
    muted = models.BooleanField(_("muted"), default=False, help_text=_("Mute notifications for this schedule."))
    intent = models.CharField(
        _("intent"),
        max_length=16,
        choices=Intent.choices,
        default=Intent.WATCH_FIND,
        help_text=_("What this schedule is for: watch & find issues, do & change, or just report."),
    )
    subscribers = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="subscribed_schedules",
        verbose_name=_("subscribers"),
        help_text=_("Other users CC'd on this schedule's finish notifications."),
    )
    sandbox_environment = models.ForeignKey(
        "sandbox_envs.SandboxEnvironment",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scheduled_jobs",
        verbose_name=_("sandbox environment"),
    )
    source_template = models.ForeignKey(
        "schedules.ScheduleTemplate",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="schedules",
        verbose_name=_("source template"),
        help_text=_("Template this schedule was created from. Cleared if the template is later deleted."),
    )

    class Meta:
        verbose_name = _("Scheduled Job")
        verbose_name_plural = _("Scheduled Jobs")
        ordering = ["-created"]
        indexes = [models.Index(fields=["is_enabled", "next_run_at"], name="sched_enabled_next_idx")]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(frequency=Frequency.CUSTOM) | ~models.Q(cron_expression=""),
                name="sched_custom_requires_cron",
            ),
            # ``choices=`` is not enforced at the DB layer, and ``.aupdate()``/raw writes
            # bypass field validation, so pin the enum here too. Mirror ``session_origin_valid``.
            models.CheckConstraint(condition=models.Q(intent__in=Intent.values), name="sched_intent_valid"),
        ]

    DUPLICABLE_FIELDS = (*_TEMPLATE_SHARED_FIELDS, "run_at", "sandbox_environment")
    DISPATCH_FAILURE_FIELDS = ("failing_since", "dispatch_error", "dispatch_error_repo_ids", "dispatch_error_model")
    IS_FAILING_FIELDS = frozenset({"failing_since", "is_enabled", "frequency"})

    def to_schedule_kwargs(self) -> dict:
        """Return the user-facing fields for the duplicate flow (owner/audit fields excluded)."""
        return {f: getattr(self, f) for f in self.DUPLICABLE_FIELDS}

    @property
    def is_fired_one_off(self) -> bool:
        """True once a ONCE schedule has fired — drives the read-only 'Fired' card state."""
        return self.frequency == Frequency.ONCE and self.run_count > 0

    @property
    def is_failing(self) -> bool:
        """True while a schedule that would run keeps failing to start — drives the 'Failing' card state.

        A failed one-off retires itself rather than being paused, so it still counts.
        """
        return self.failing_since is not None and (self.is_enabled or self.frequency == Frequency.ONCE)

    @property
    def is_paused(self) -> bool:
        """Off by the owner's hand, as ``PAUSED`` filters: a failing or fired one-off is off for its own reasons."""
        return not self.is_enabled and not self.is_failing and not self.is_fired_one_off

    def advance_after_dispatch(self, after: datetime) -> list[str]:
        """Transition next-run state after a dispatch, returning the mutated field names.

        ONCE schedules retire (``is_enabled=False``, ``next_run_at=None``) so the dispatcher
        cannot re-fire them; recurring schedules advance to the next cron tick.
        """
        if self.frequency == Frequency.ONCE:
            self.is_enabled = False
            self.next_run_at = None
            return ["is_enabled", "next_run_at"]
        return self.compute_next_run(after=after)

    def record_dispatch_failure(
        self, error: DispatchError, *, at: datetime, repo_ids: Sequence[str] = (), model: str = ""
    ) -> list[str]:
        """Record a failed dispatch, returning the mutated field names. ``model`` is the owner's default model that
        failed it, kept so the banner names it after an admin changes the default.

        ``failing_since`` keeps the streak's first failure; it is part of the owner notice's dedupe key.
        """
        if self.failing_since is None:
            self.failing_since = at
        self.dispatch_error = error
        self.dispatch_error_repo_ids = list(repo_ids)
        self.dispatch_error_model = model
        return list(self.DISPATCH_FAILURE_FIELDS)

    def clear_dispatch_failure(self) -> list[str]:
        """End the failing streak, returning the mutated field names: none when there is no streak to end."""
        if not any(getattr(self, field) for field in self.DISPATCH_FAILURE_FIELDS):
            return []
        self.failing_since = None
        self.dispatch_error = ""
        self.dispatch_error_repo_ids = []
        self.dispatch_error_model = ""
        return list(self.DISPATCH_FAILURE_FIELDS)

    @property
    def is_access_denied(self) -> bool:
        return self.dispatch_error == DispatchError.REPO_ACCESS_DENIED

    @property
    def is_default_model_unusable(self) -> bool:
        return self.dispatch_error == DispatchError.DEFAULT_MODEL_UNUSABLE

    @property
    def dispatch_error_message(self) -> str:
        if self.is_access_denied:
            repos = ", ".join(self.dispatch_error_repo_ids)
            if self.user_id is not None and self.user.is_service_account:
                return _("{account} can't reach {repos}").format(account=self.user.name, repos=repos)
            return _("Couldn't confirm the owner's write access to {repos}").format(repos=repos)
        if self.is_default_model_unusable:
            return _("{account}'s default model, {model}, is no longer available").format(
                account=self.user.name, model=self.dispatch_error_model
            )
        if self.dispatch_error == DispatchError.UNEXPECTED:
            return str(_("The last run couldn't start because of an unexpected error"))
        return ""

    def unusable_default_model_cause(self, model: str) -> str:
        """Why the owner's default ``model`` keeps this schedule from running, and how to fix it."""
        return _(
            "{account}'s default model, {model}, is no longer available. Pick another on {account}'s page, or set a "
            "model on this schedule."
        ).format(account=self.user.name, model=model)

    @property
    def dispatch_failure_outlook(self) -> str:
        """What happens next to a failing schedule, shared by the edit-page banner and the owner notice."""
        if self.is_enabled:
            return str(_("DAIV tries again at the next scheduled time."))
        if self.frequency == Frequency.ONCE:
            return str(
                _(
                    "It was a one-off, so it won't try again on its own. "
                    "To retry, give it a new date and time and enable it."
                )
            )
        return str(_("It's paused, so it won't try again until it's enabled."))

    def __str__(self) -> str:
        return self.name

    def clean(self) -> None:
        super().clean()
        _validate_frequency_fields(
            frequency=self.frequency,  # ty: ignore[invalid-argument-type]
            cron_expression=self.cron_expression,
            time=self.time,
            days_of_week=self.days_of_week,
            run_at=self.run_at,
            require_run_at=True,
        )
        self.days_of_week = sorted(self.days_of_week)

    def get_effective_cron(self) -> str:
        """Return the five-field cron expression for this schedule."""
        if self.frequency == Frequency.ONCE:
            raise ValueError("ONCE frequency has no cron expression")
        if self.frequency == Frequency.CUSTOM:
            if not self.cron_expression:
                raise ValueError("Custom frequency requires a cron_expression")
            return self.cron_expression

        if self.frequency == Frequency.HOURLY:
            return "0 * * * *"

        if self.time is None:
            raise ValueError(f"Frequency '{self.frequency}' requires a time value")

        minute = self.time.minute
        hour = self.time.hour

        if self.frequency == Frequency.DAILY:
            return f"{minute} {hour} * * *"
        if self.frequency == Frequency.WEEKDAYS:
            return f"{minute} {hour} * * 1-5"
        if self.frequency == Frequency.WEEKLY:
            return f"{minute} {hour} * * {','.join(map(str, self.days_of_week))}"

        raise ValueError(f"Unknown frequency: {self.frequency}")

    def compute_next_run(self, after: datetime | None = None, zone: ZoneInfo | None = None) -> list[str]:
        """Set ``next_run_at`` from the cron expression and time zone, returning the mutated field names.

        A recurring schedule's next fire time is calculated in ``zone``, the instance's time zone unless given, so
        that DST transitions are handled correctly, then stored as UTC, and ``zone`` is recorded in ``time_zone``. It
        reads the setting rather than the active zone, which an MCP handler does not have. A one-off's ``run_at``
        keeps the zone recorded by whoever read it.

        Raises:
            ValueError: If the frequency/cron configuration is invalid.
        """
        if self.frequency == Frequency.ONCE:
            if self.run_at is None:
                raise ValueError("ONCE frequency requires a run_at value")
            if self.run_at <= timezone.now() - RUN_AT_GRACE:
                raise ValueError(gettext("ONCE schedule run_at is in the past; cannot re-arm (use Duplicate)"))
            self.next_run_at = self.run_at
            return ["next_run_at"]

        if after is None:
            after = timezone.now()

        zone = zone or site_settings.tzinfo
        local_now = timezone.localtime(after, zone)
        cron_iter = croniter(self.get_effective_cron(), local_now)
        next_local = cron_iter.get_next(datetime)
        self.next_run_at = next_local.astimezone(UTC)
        self.time_zone = zone.key
        return ["next_run_at", "time_zone"]

    def move_time_zone(self, current: ZoneInfo, now: datetime) -> list[str]:
        """Keep the clock times this schedule keeps in the zone it records in ``current``, and record ``current``;
        returns the mutated field names.

        A one-off that has not run keeps its clock time, paused or not, and only an enabled one is armed; a moment that
        has passed fires at the dispatcher's next pass. An armed recurring schedule keeps its next run's clock time, or
        when that has passed in ``current`` gets its first tick after ``now``, so a westward change runs no time of day
        twice. An overdue one keeps its catch-up run, and a paused one computes its next run when it resumes.

        Raises:
            ValueError: If the frequency/cron configuration is invalid.
            ZoneInfoNotFoundError: If the recorded zone is no longer known.
        """
        previous = ZoneInfo(self.time_zone)
        self.time_zone = current.key

        def same_clock(moment: datetime) -> datetime:
            return timezone.make_aware(timezone.localtime(moment, previous).replace(tzinfo=None), current)

        if self.frequency == Frequency.ONCE:
            if self.run_at is None or self.is_fired_one_off:
                return ["time_zone"]
            self.run_at = same_clock(self.run_at)
            if not self.is_enabled:
                return ["time_zone", "run_at"]
            self.next_run_at = self.run_at
            return ["time_zone", "run_at", "next_run_at"]
        if not self.is_enabled or self.next_run_at is None or self.next_run_at <= now:
            return ["time_zone"]
        # croniter's next tick is strictly after its start, so start just before the moved tick to keep it.
        return self.compute_next_run(after=max(now, same_clock(self.next_run_at) - timedelta(seconds=1)), zone=current)


class ScheduleTemplate(_SummaryMixin, _RepoListMixin, TimeStampedModel):
    """An admin-curated blueprint users can start a scheduled job from.

    Templates are decoupled from schedules: values are copied at create time,
    so editing or deleting a template never affects existing schedules.
    """

    SCHEDULE_FIELDS = _TEMPLATE_SHARED_FIELDS
    repos_may_be_empty = True
    # Coupled to ``to_picker_dict()``: every field read there must be in this
    # tuple or ``.only(*PICKER_FIELDS)`` queries will trigger a deferred-field
    # fetch per row. ``prompt`` is deliberately excluded.
    PICKER_FIELDS = (
        "id",
        "name",
        "description",
        "repos",
        "frequency",
        "cron_expression",
        "time",
        "days_of_week",
        "agent_model",
        "agent_thinking_level",
    )

    name = models.CharField(_("name"), max_length=200, unique=True)
    description = models.TextField(_("description"), blank=True, default="")
    prompt = models.TextField(_("prompt"), help_text=_("What the agent should do."))
    repos = models.JSONField(
        _("default repositories"),
        blank=True,
        default=list,
        help_text=_(
            "List of {repo_id, ref} entries that pre-fill the schedule's repo picker. Leave empty to let users choose."
        ),
    )  # ty: ignore[invalid-assignment]
    frequency = models.CharField(_("frequency"), max_length=10, choices=Frequency.choices, default=Frequency.DAILY)  # ty: ignore[invalid-assignment]
    cron_expression = models.CharField(_("cron expression"), max_length=100, blank=True, default="")  # ty: ignore[invalid-assignment]
    time = models.TimeField(_("time"), null=True, blank=True)  # ty: ignore[invalid-assignment]
    days_of_week = models.JSONField(_("days of week"), default=list, blank=True)  # ty: ignore[invalid-assignment]
    agent_model = models.CharField(_("agent model"), max_length=255, blank=True, default="")
    agent_thinking_level = models.CharField(
        _("agent thinking level"), max_length=20, blank=True, default="", choices=ThinkingLevelChoices.choices
    )
    muted = models.BooleanField(
        _("muted"), default=False, help_text=_("Default mute state copied to schedules created from this template.")
    )
    intent = models.CharField(
        _("intent"),
        max_length=16,
        choices=Intent.choices,
        default=Intent.WATCH_FIND,
        help_text=_("What this schedule is for: watch & find issues, do & change, or just report."),
    )
    created_by = models.ForeignKey(  # ty: ignore[deprecated]
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_schedule_templates",
        verbose_name=_("created by"),
    )

    class Meta:
        verbose_name = _("Schedule Template")
        verbose_name_plural = _("Schedule Templates")
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(frequency=Frequency.CUSTOM) | ~models.Q(cron_expression=""),
                name="tpl_custom_requires_cron",
            ),
            # Pin the enum at the DB layer (mirror ``session_origin_valid``); ``.aupdate()``/raw
            # writes bypass ``choices=`` field validation.
            models.CheckConstraint(condition=models.Q(intent__in=Intent.values), name="tpl_intent_valid"),
        ]

    def __str__(self) -> str:
        return self.name

    def clean(self) -> None:
        super().clean()
        _validate_frequency_fields(
            frequency=self.frequency,  # ty: ignore[invalid-argument-type]
            cron_expression=self.cron_expression,
            time=self.time,
            days_of_week=self.days_of_week,
            require_run_at=False,
        )
        self.days_of_week = sorted(self.days_of_week)

    def to_schedule_kwargs(self) -> dict:
        return {f: getattr(self, f) for f in self.SCHEDULE_FIELDS}

    @property
    def agent_model_display(self) -> str:
        return display_model_name(str(self.agent_model), max_len=MODEL_NAME_MAX_LEN)

    @classmethod
    def picker_payload(cls) -> list[dict]:
        """The gallery drawer's JSON payload, most-used templates first."""
        templates = (
            cls.objects
            .only(*cls.PICKER_FIELDS)
            .annotate(usage_count=models.Count("schedules"))
            .order_by("-usage_count", "name")
        )
        return [template.to_picker_dict() for template in templates]

    def to_picker_dict(self) -> dict:
        """Serialize into the JSON shape the gallery drawer consumes.

        Deliberately excludes ``prompt`` — the gallery shows the description only;
        the prompt flows through the server-side ``?template=<id>`` prefill path.
        """
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "repos": self.repos,
            "repos_summary": self.repos_summary,
            "frequency_display": self.get_frequency_display(),  # ty: ignore[missing-attribute]
            "frequency_summary": self.frequency_summary,
            "agent_model": self.agent_model,
            "agent_model_display": self.agent_model_display,
            "agent_thinking_level": self.agent_thinking_level,
            "agent_thinking_level_display": display_thinking_level(str(self.agent_thinking_level)),
        }
