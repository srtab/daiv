from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from schedules.cadence import NextRun, relative_day, summary_chips, upcoming_runs
from schedules.models import Frequency, ScheduledJob

WEEKLY_9AM = {"frequency": Frequency.WEEKLY, "time": time(9)}
LISBON = ZoneInfo("Europe/Lisbon")
MONDAY_10AM = datetime(2026, 12, 7, 10, 0, tzinfo=LISBON)


@pytest.fixture(autouse=True)
def _lisbon(settings):
    settings.TIME_ZONE = "Europe/Lisbon"


def _at(day: int, hour: int = 9, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=LISBON)


def test_upcoming_weekdays_skips_the_weekend():
    schedule = ScheduledJob(frequency=Frequency.WEEKDAYS, time=time(9))

    runs = upcoming_runs(schedule, now=_at(11, 10))

    assert [run.at for run in runs] == [_at(14), _at(15), _at(16)]


def test_upcoming_weekly_days():
    schedule = ScheduledJob(frequency=Frequency.WEEKLY, time=time(9), days_of_week=[1, 4])

    runs = upcoming_runs(schedule, now=MONDAY_10AM)

    assert [run.at for run in runs] == [_at(10), _at(14), _at(17)]


def test_upcoming_runs_read_in_local_time(settings):
    schedule = ScheduledJob(frequency=Frequency.DAILY, time=time(9))

    [run] = upcoming_runs(schedule, count=1, now=MONDAY_10AM.astimezone(ZoneInfo("UTC")))

    assert run == NextRun(at=_at(8), relative="Tomorrow")
    assert run.at.tzname() == "WET"


def test_upcoming_once_in_the_future_is_its_date():
    schedule = ScheduledJob(frequency=Frequency.ONCE, run_at=_at(9, 14))

    assert [run.at for run in upcoming_runs(schedule, now=MONDAY_10AM)] == [_at(9, 14)]


def test_upcoming_once_in_the_past_is_empty():
    schedule = ScheduledJob(frequency=Frequency.ONCE, run_at=_at(6, 14))

    assert upcoming_runs(schedule, now=MONDAY_10AM) == []


def test_upcoming_once_just_past_is_still_due_as_a_save_accepts_it():
    schedule = ScheduledJob(frequency=Frequency.ONCE, run_at=MONDAY_10AM)

    assert [run.at for run in upcoming_runs(schedule, now=MONDAY_10AM + timedelta(seconds=30))] == [MONDAY_10AM]


def test_upcoming_ignores_is_enabled():
    schedule = ScheduledJob(frequency=Frequency.DAILY, time=time(9), is_enabled=False)

    assert len(upcoming_runs(schedule, now=MONDAY_10AM)) == 3


@pytest.mark.parametrize(
    ("at", "expected"), [(_at(7, 23, 59), "Today"), (_at(8, 0, 1), "Tomorrow"), (_at(10), "In 3 days")]
)
def test_relative_day(at, expected):
    assert relative_day(at, MONDAY_10AM) == expected


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"frequency": Frequency.HOURLY}, ("Every hour", "")),
        ({"frequency": Frequency.DAILY, "time": time(9)}, ("Every day", "09:00 WET")),
        ({"frequency": Frequency.WEEKDAYS, "time": time(9)}, ("Every weekday", "09:00 WET")),
        ({"frequency": Frequency.WEEKLY, "time": time(9), "days_of_week": [4, 1]}, ("Every Mon, Thu", "09:00 WET")),
        ({"frequency": Frequency.WEEKLY, "time": time(9), "days_of_week": [0, 6]}, ("Every Sat, Sun", "09:00 WET")),
        ({"frequency": Frequency.WEEKLY, "time": time(9), "days_of_week": list(range(7))}, ("Every day", "09:00 WET")),
        (
            {"frequency": Frequency.WEEKLY, "time": time(9), "days_of_week": [1, 2, 3, 4, 5]},
            ("Every weekday", "09:00 WET"),
        ),
        ({"frequency": Frequency.CUSTOM, "cron_expression": "0 17 * * 5"}, ("Custom", "0 17 * * 5")),
        ({"frequency": Frequency.ONCE, "run_at": _at(9, 14)}, ("Once", "Dec 9, 14:00 WET")),
    ],
)
def test_summary_chips(fields, expected):
    assert summary_chips(ScheduledJob(**fields), now=MONDAY_10AM) == expected


def test_summary_chips_name_the_time_zone_of_the_first_run():
    schedule = ScheduledJob(frequency=Frequency.DAILY, time=time(9))

    assert summary_chips(schedule, now=datetime(2026, 3, 28, 12, tzinfo=LISBON)) == ("Every day", "09:00 WEST")


def test_countdown_moved_to_schedules():
    from schedules.cadence import countdown

    assert countdown(timedelta(hours=2, minutes=5)) == "in 2 h 5 m"
