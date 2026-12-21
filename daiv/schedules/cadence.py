"""When a schedule runs next, in words: the next-run preview, the cadence chips and the countdown."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from django.utils import timezone
from django.utils.formats import date_format, time_format
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from croniter import croniter

from schedules.models import RUN_AT_GRACE, Frequency

if TYPE_CHECKING:
    from datetime import timedelta

    from schedules.models import ScheduledJob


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


@dataclass(frozen=True, slots=True)
class NextRun:
    at: datetime
    relative: str


def relative_day(at: datetime, now: datetime) -> str:
    """How far ``at`` is from ``now`` in calendar days of the local time zone."""
    days = (timezone.localtime(at).date() - timezone.localtime(now).date()).days
    if days <= 0:
        return _("Today")
    if days == 1:
        return _("Tomorrow")
    return ngettext("In %(count)d day", "In %(count)d days", days) % {"count": days}


def upcoming_runs(schedule: ScheduledJob, *, count: int = 3, now: datetime | None = None) -> list[NextRun]:
    """The schedule's next ``count`` firings after ``now``, in local time, paused or not."""
    now = now or timezone.now()
    if schedule.frequency == Frequency.ONCE:
        if schedule.run_at is None or schedule.run_at <= now - RUN_AT_GRACE:
            return []
        at = timezone.localtime(schedule.run_at)
        return [NextRun(at=at, relative=relative_day(at, now))]
    ticks = croniter(schedule.get_effective_cron(), timezone.localtime(now))
    runs = []
    for _tick in range(count):
        at = timezone.localtime(ticks.get_next(datetime))
        runs.append(NextRun(at=at, relative=relative_day(at, now)))
    return runs


def cadence_preview(schedule: ScheduledJob, *, now: datetime | None = None) -> dict:
    """The Next runs card and the summary chips for ``schedule``'s cadence."""
    now = now or timezone.now()
    next_runs = upcoming_runs(schedule, now=now)
    return {
        "next_runs": next_runs,
        "countdown_text": countdown(next_runs[0].at - now) if next_runs else "",
        "summary": summary_chips(schedule, now=now, next_runs=next_runs),
        "error": "",
    }


def summary_chips(
    schedule: ScheduledJob, *, now: datetime | None = None, next_runs: list[NextRun] | None = None
) -> tuple[str, str]:
    """The Schedule card's two chips: the cadence in words and the time it runs at, with the time zone of
    its first run (``next_runs``, computed when not given)."""
    now = now or timezone.now()
    if schedule.frequency == Frequency.HOURLY:
        return _("Every hour"), ""
    if schedule.frequency == Frequency.CUSTOM:
        return _("Custom"), schedule.cron_expression
    if schedule.frequency == Frequency.ONCE:
        if schedule.run_at is None:
            return _("Once"), ""
        local = timezone.localtime(schedule.run_at)
        return _("Once"), f"{date_format(local, 'SHORT_DATETIME_FORMAT')} {local.tzname()}"
    if schedule.time is None:
        return _cadence_words(schedule), ""
    if next_runs is None:
        next_runs = upcoming_runs(schedule, count=1, now=now)
    zone = next_runs[0].at.tzname() if next_runs else timezone.localtime(now).tzname()
    return _cadence_words(schedule), f"{time_format(schedule.time)} {zone}"


def _cadence_words(schedule: ScheduledJob) -> str:
    frequency = schedule.effective_frequency
    if frequency == Frequency.DAILY:
        return _("Every day")
    if frequency == Frequency.WEEKDAYS:
        return _("Every weekday")
    return _("Every %(days)s") % {"days": schedule.day_names}
