from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.utils import timezone, translation

import pytest

from core.models import SiteConfiguration
from schedules.models import FIRED_ONE_OFF, DispatchError, Frequency, Intent, ScheduledJob, ScheduleTemplate


@pytest.mark.django_db
class TestScheduledJobMuted:
    def _make(self, user, **overrides):
        defaults = {
            "user": user,
            "name": "s",
            "prompt": "p",
            "frequency": "daily",
            "time": "12:00",
            "repos": [{"repo_id": "x/y", "ref": ""}],
        }
        defaults.update(overrides)
        return ScheduledJob(**defaults)

    def test_defaults_to_unmuted(self, member_user):
        s = self._make(member_user)
        s.full_clean()
        assert s.muted is False

    def test_accepts_muted(self, member_user):
        s = self._make(member_user, muted=True)
        s.full_clean()  # no error
        assert s.muted is True


@pytest.mark.django_db
class TestScheduledJobSubscribers:
    def _make(self, user, **overrides):
        defaults = {
            "user": user,
            "name": "s",
            "prompt": "p",
            "repos": [{"repo_id": "x/y", "ref": ""}],
            "frequency": "daily",
            "time": "12:00",
        }
        defaults.update(overrides)
        return ScheduledJob.objects.create(**defaults)

    def test_subscribers_empty_by_default(self, member_user):
        job = self._make(member_user)
        assert list(job.subscribers.all()) == []

    def test_add_and_remove_subscribers(self, member_user, admin_user):
        job = self._make(member_user)
        job.subscribers.add(admin_user)
        assert list(job.subscribers.all()) == [admin_user]
        job.subscribers.remove(admin_user)
        assert list(job.subscribers.all()) == []

    def test_deleting_subscriber_user_removes_membership(self, member_user, admin_user):
        job = self._make(member_user)
        job.subscribers.add(admin_user)
        admin_user.delete()
        job.refresh_from_db()
        assert list(job.subscribers.all()) == []

    def test_reverse_accessor_subscribed_schedules(self, member_user, admin_user):
        job = self._make(member_user)
        job.subscribers.add(admin_user)
        assert list(admin_user.subscribed_schedules.all()) == [job]


@pytest.mark.django_db
class TestScheduledJobRepos:
    def _make(self, user, **overrides):
        defaults = {
            "user": user,
            "name": "s",
            "prompt": "p",
            "repos": [{"repo_id": "x/y", "ref": "main"}],
            "frequency": Frequency.DAILY,
            "time": "12:00",
        }
        defaults.update(overrides)
        return ScheduledJob.objects.create(**defaults)

    def test_repos_field_accepts_list_of_dicts(self, member_user):
        s = self._make(member_user, repos=[{"repo_id": "a/b", "ref": ""}, {"repo_id": "c/d", "ref": "dev"}])
        s.refresh_from_db()
        assert s.repos == [{"repo_id": "a/b", "ref": ""}, {"repo_id": "c/d", "ref": "dev"}]

    def test_last_run_batch_id_defaults_to_none(self, member_user):
        s = self._make(member_user)
        assert s.last_run_batch_id is None


@pytest.mark.django_db
class TestScheduledJobReposClean:
    def _build(self, user, **overrides):
        defaults = {
            "user": user,
            "name": "s",
            "prompt": "p",
            "frequency": Frequency.DAILY,
            "time": "12:00",
            "repos": [{"repo_id": "x/y", "ref": ""}],
        }
        defaults.update(overrides)
        return ScheduledJob(**defaults)

    def test_empty_repos_rejected(self, member_user):
        from django.core.exceptions import ValidationError

        s = self._build(member_user, repos=[])
        with pytest.raises(ValidationError) as exc:
            s.full_clean()
        assert "repos" in exc.value.error_dict

    def test_oversized_repos_rejected(self, member_user):
        from django.core.exceptions import ValidationError

        s = self._build(member_user, repos=[{"repo_id": f"r/{i}", "ref": ""} for i in range(21)])
        with pytest.raises(ValidationError) as exc:
            s.full_clean()
        assert "repos" in exc.value.error_dict

    def test_saved_repos_over_a_lowered_limit_no_longer_validate(self, member_user, monkeypatch):
        s = self._build(member_user, repos=[{"repo_id": f"r/{i}", "ref": ""} for i in range(5)])
        s.save()
        monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", "3")

        with pytest.raises(ValidationError) as exc:
            s.full_clean()

        assert exc.value.message_dict["repos"] == ["At most 3 repositories allowed per submission."]

    def test_malformed_entry_rejected(self, member_user):
        from django.core.exceptions import ValidationError

        s = self._build(member_user, repos=[{"repo_id": "", "ref": "main"}])
        with pytest.raises(ValidationError) as exc:
            s.full_clean()
        assert "repos" in exc.value.error_dict

    def test_missing_ref_key_rejected(self, member_user):
        from django.core.exceptions import ValidationError

        s = self._build(member_user, repos=[{"repo_id": "x/y"}])
        with pytest.raises(ValidationError) as exc:
            s.full_clean()
        assert "repos" in exc.value.error_dict

    def test_duplicate_entries_rejected(self, member_user):
        from django.core.exceptions import ValidationError

        s = self._build(member_user, repos=[{"repo_id": "x/y", "ref": ""}, {"repo_id": "x/y", "ref": ""}])
        with pytest.raises(ValidationError) as exc:
            s.full_clean()
        assert "repos" in exc.value.error_dict

    def test_valid_repos_passes(self, member_user):
        s = self._build(member_user, repos=[{"repo_id": "a/b", "ref": ""}, {"repo_id": "c/d", "ref": "dev"}])
        s.full_clean()  # no raise


def _future(seconds: int = 3600) -> datetime:
    return timezone.now() + timedelta(seconds=seconds)


@pytest.mark.django_db
class TestScheduledJobOnceValidation:
    def _make(self, user, **overrides):
        defaults = {
            "user": user,
            "name": "one-off",
            "prompt": "p",
            "repos": [{"repo_id": "x/y", "ref": ""}],
            "frequency": Frequency.ONCE,
            "run_at": _future(),
        }
        defaults.update(overrides)
        return ScheduledJob(**defaults)

    def test_once_with_future_run_at_is_valid(self, member_user):
        self._make(member_user).full_clean()  # no error

    def test_once_without_run_at_raises(self, member_user):
        with pytest.raises(ValidationError) as exc:
            self._make(member_user, run_at=None).full_clean()
        assert "run_at" in exc.value.message_dict

    def test_once_with_past_run_at_raises(self, member_user):
        past = timezone.now() - timedelta(minutes=5)
        with pytest.raises(ValidationError) as exc:
            self._make(member_user, run_at=past).full_clean()
        assert "run_at" in exc.value.message_dict

    def test_non_once_with_run_at_raises(self, member_user):
        with pytest.raises(ValidationError) as exc:
            self._make(member_user, frequency=Frequency.DAILY, time="09:00", run_at=_future()).full_clean()
        assert "run_at" in exc.value.message_dict

    def test_once_compute_next_run_uses_run_at(self, member_user):
        target = _future(7200)
        job = self._make(member_user, run_at=target)
        job.compute_next_run()
        assert job.next_run_at == target

    def test_once_get_effective_cron_raises(self, member_user):
        job = self._make(member_user)
        with pytest.raises(ValueError, match="ONCE"):
            job.get_effective_cron()


@pytest.mark.django_db
class TestScheduleTemplateOnceValidation:
    def test_template_accepts_once_without_run_at(self):
        from schedules.models import ScheduleTemplate

        ScheduleTemplate(name="t", prompt="p", frequency=Frequency.ONCE).full_clean()  # no error


@pytest.mark.django_db
class TestScheduledJobToScheduleKwargs:
    def test_returns_user_facing_fields(self, member_user):
        future = _future()
        job = ScheduledJob.objects.create(
            user=member_user,
            name="one-off",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.ONCE,
            run_at=future,
            agent_model="openrouter:anthropic/claude-opus-4.6",
            agent_thinking_level="high",
            muted=True,
        )
        kwargs = job.to_schedule_kwargs()
        assert kwargs == {
            "name": "one-off",
            "prompt": "p",
            "repos": [{"repo_id": "x/y", "ref": ""}],
            "frequency": Frequency.ONCE,
            "cron_expression": "",
            "time": None,
            "days_of_week": [],
            "run_at": future,
            "agent_model": "openrouter:anthropic/claude-opus-4.6",
            "agent_thinking_level": "high",
            "muted": True,
            "intent": Intent.WATCH_FIND,
            "sandbox_environment": None,
        }


@pytest.mark.django_db
class TestScheduledJobIsFiredOneOff:
    def test_false_before_fire(self, member_user):
        job = ScheduledJob(
            user=member_user,
            name="o",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.ONCE,
            run_at=_future(),
        )
        assert job.is_fired_one_off is False

    def test_true_after_fire(self, member_user):
        job = ScheduledJob(
            user=member_user,
            name="o",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.ONCE,
            run_at=_future(),
            run_count=1,
        )
        assert job.is_fired_one_off is True

    def test_false_for_recurring_even_after_runs(self, member_user):
        job = ScheduledJob(
            user=member_user,
            name="d",
            prompt="p",
            repos=[{"repo_id": "x/y", "ref": ""}],
            frequency=Frequency.DAILY,
            time="09:00",
            run_count=42,
        )
        assert job.is_fired_one_off is False


class TestIntentEnum:
    def test_values(self):
        assert set(Intent.values) == {"watch-find", "do-change", "report"}

    def test_finding_bearing_excludes_report(self):
        assert Intent.finding_bearing() == frozenset({Intent.WATCH_FIND, Intent.DO_CHANGE})


@pytest.mark.django_db
class TestScheduledJobIntent:
    def _make(self, user, **overrides):
        defaults = {
            "user": user,
            "name": "s",
            "prompt": "p",
            "frequency": Frequency.DAILY,
            "time": "12:00",
            "repos": [{"repo_id": "x/y", "ref": ""}],
        }
        defaults.update(overrides)
        return ScheduledJob.objects.create(**defaults)

    def test_defaults_to_watch_find(self, member_user):
        job = self._make(member_user)
        job.refresh_from_db()
        assert job.intent == Intent.WATCH_FIND

    def test_accepts_do_change(self, member_user):
        job = self._make(member_user, intent=Intent.DO_CHANGE)
        job.refresh_from_db()
        assert job.intent == Intent.DO_CHANGE

    def test_check_constraint_rejects_unknown_value(self, member_user):
        # ``create()`` bypasses ``full_clean``/``choices=`` validation, so the DB
        # CheckConstraint is the guarantee against an out-of-enum write.
        with pytest.raises(IntegrityError):
            self._make(member_user, intent="bogus")


def test_intent_constraint_literals_match_enum():
    """The CheckConstraint literals are serialized into the migration; guard against the
    enum drifting away from ``sched_intent_valid`` / ``tpl_intent_valid``."""
    for model, name in ((ScheduledJob, "sched_intent_valid"), (ScheduleTemplate, "tpl_intent_valid")):
        constraint = next(c for c in model._meta.constraints if c.name == name)
        conditions = dict(constraint.condition.children)
        assert set(conditions["intent__in"]) == set(Intent.values)


@pytest.mark.django_db
def test_scheduledjob_mcp_overrides_defaults_to_empty_dict(member_user):
    job = ScheduledJob.objects.create(
        user=member_user, name="n", prompt="p", repos=[{"repo_id": "g/r", "ref": ""}], frequency=Frequency.HOURLY
    )
    assert job.mcp_overrides == {}


class TestScheduledJobDispatchFailure:
    @staticmethod
    def _job(**overrides):
        return ScheduledJob(name="s", prompt="p", repos=[{"repo_id": "a/b", "ref": ""}], **overrides)

    def test_first_failure_starts_the_streak(self):
        job = self._job()
        at = timezone.now()

        job.record_dispatch_failure(DispatchError.REPO_ACCESS_DENIED, at=at, repo_ids=["a/b"])

        assert job.failing_since == at
        assert job.dispatch_error == DispatchError.REPO_ACCESS_DENIED
        assert job.dispatch_error_repo_ids == ["a/b"]

    def test_a_later_failure_keeps_the_streak_start(self):
        started = timezone.now() - timedelta(days=1)
        job = self._job(
            failing_since=started, dispatch_error=DispatchError.REPO_ACCESS_DENIED, dispatch_error_repo_ids=["a/b"]
        )

        job.record_dispatch_failure(DispatchError.UNEXPECTED, at=timezone.now())

        assert job.failing_since == started
        assert job.dispatch_error == DispatchError.UNEXPECTED
        assert job.dispatch_error_repo_ids == []

    def test_clearing_ends_the_streak(self):
        job = self._job(
            failing_since=timezone.now(),
            dispatch_error=DispatchError.REPO_ACCESS_DENIED,
            dispatch_error_repo_ids=["a/b"],
        )

        fields = job.clear_dispatch_failure()

        assert (job.failing_since, job.dispatch_error, job.dispatch_error_repo_ids) == (None, "", [])
        assert set(fields) == {"failing_since", "dispatch_error", "dispatch_error_repo_ids", "dispatch_error_model"}

    def test_an_unusable_default_model_keeps_the_model_until_another_failure(self):
        job = self._job()

        job.record_dispatch_failure(DispatchError.DEFAULT_MODEL_UNUSABLE, at=timezone.now(), model="off:model-x")
        recorded = (job.dispatch_error_model, job.is_default_model_unusable)
        job.record_dispatch_failure(DispatchError.UNEXPECTED, at=timezone.now())

        assert recorded == ("off:model-x", True)
        assert (job.dispatch_error_model, job.is_default_model_unusable) == ("", False)

    def test_clearing_without_a_streak_mutates_nothing(self):
        assert self._job().clear_dispatch_failure() == []

    @pytest.mark.parametrize(
        ("error", "repo_ids", "expected"),
        [
            (DispatchError.REPO_ACCESS_DENIED, ["a/b", "c/d"], "Couldn't confirm the owner's write access to a/b, c/d"),
            (DispatchError.UNEXPECTED, [], "The last run couldn't start because of an unexpected error"),
            ("", [], ""),
        ],
    )
    def test_dispatch_error_message(self, error, repo_ids, expected):
        job = self._job(dispatch_error=error, dispatch_error_repo_ids=repo_ids)

        assert job.dispatch_error_message == expected

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("owner", "expected"),
        [
            ("service_account", "RT can't reach acme/infra, acme/web"),
            ("member_user", "Couldn't confirm the owner's write access to acme/infra, acme/web"),
        ],
    )
    def test_an_access_denial_names_a_service_account_owner(self, request, owner, expected):
        job = self._job(
            user=request.getfixturevalue(owner),
            dispatch_error=DispatchError.REPO_ACCESS_DENIED,
            dispatch_error_repo_ids=["acme/infra", "acme/web"],
        )

        assert job.dispatch_error_message == expected

    @pytest.mark.parametrize(
        ("frequency", "is_enabled", "failing", "expected"),
        [
            (Frequency.DAILY, True, True, True),
            (Frequency.DAILY, False, True, False),
            (Frequency.ONCE, True, True, True),
            (Frequency.ONCE, False, True, True),
            (Frequency.DAILY, True, False, False),
        ],
    )
    def test_is_failing_counts_a_retired_one_off_but_not_a_paused_schedule(
        self, frequency, is_enabled, failing, expected
    ):
        job = self._job(frequency=frequency, is_enabled=is_enabled, failing_since=timezone.now() if failing else None)

        assert job.is_failing is expected

    @pytest.mark.parametrize(
        ("frequency", "is_enabled", "expected"),
        [
            (Frequency.DAILY, True, "DAIV tries again at the next scheduled time."),
            (Frequency.ONCE, True, "DAIV tries again at the next scheduled time."),
            (Frequency.DAILY, False, "It's paused, so it won't try again until it's enabled."),
            (
                Frequency.ONCE,
                False,
                "It was a one-off, so it won't try again on its own. "
                "To retry, give it a new date and time and enable it.",
            ),
        ],
    )
    def test_outlook_follows_whether_the_schedule_will_run_again(self, frequency, is_enabled, expected):
        assert self._job(frequency=frequency, is_enabled=is_enabled).dispatch_failure_outlook == expected


@pytest.mark.django_db
def test_failing_selects_the_schedules_is_failing_holds_for(member_user):
    def job(name, **fields):
        return ScheduledJob.objects.create(
            user=member_user, name=name, prompt="p", repos=[{"repo_id": "a/b", "ref": ""}], **fields
        )

    now = timezone.now()
    older = job("older", failing_since=now - timedelta(days=1))
    retired = job("retired", frequency=Frequency.ONCE, is_enabled=False, failing_since=now)
    job("paused", is_enabled=False, failing_since=now)
    job("healthy")

    assert set(ScheduledJob.objects.failing()) == {retired, older}


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"frequency": Frequency.HOURLY}, "Every hour"),
        ({"frequency": Frequency.WEEKDAYS, "time": time(9, 0)}, "Weekdays at 09:00"),
        ({"frequency": Frequency.CUSTOM, "cron_expression": "0 17 * * 5"}, "Custom: 0 17 * * 5"),
        ({"frequency": Frequency.ONCE, "run_at": datetime(2026, 12, 3, 14, 0, tzinfo=UTC)}, "Once: Dec 3, 14:00"),
    ],
)
def test_job_frequency_summary(settings, fields, expected):
    settings.TIME_ZONE = "UTC"

    assert ScheduledJob(**fields).frequency_summary == expected


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"frequency": Frequency.WEEKDAYS, "time": time(9, 0)}, "09:00"),
        ({"frequency": Frequency.ONCE, "run_at": datetime(2026, 12, 3, 14, 0, tzinfo=UTC)}, "03/12, 14:00"),
    ],
)
def test_a_portuguese_frequency_summary_writes_its_date_day_first(settings, fields, expected):
    settings.TIME_ZONE = "UTC"

    with translation.override("pt"):
        assert ScheduledJob(**fields).frequency_summary.endswith(expected)


def test_job_repos_summary_counts_the_rest():
    job = ScheduledJob(
        repos=[{"repo_id": "srtab/daiv", "ref": ""}, {"repo_id": "a/b", "ref": ""}, {"repo_id": "c/d", "ref": ""}]
    )

    assert job.repos_summary == "srtab/daiv +2 more"


@pytest.mark.django_db
def test_fired_one_off_selects_the_schedules_is_fired_one_off_holds_for(member_user):
    def job(name, **fields):
        return ScheduledJob.objects.create(
            user=member_user, name=name, prompt="p", repos=[{"repo_id": "a/b", "ref": ""}], **fields
        )

    fired = job("fired", frequency=Frequency.ONCE, is_enabled=False, run_count=1)
    job("pending", frequency=Frequency.ONCE, run_at=timezone.now() + timedelta(days=1))
    job("recurring", frequency=Frequency.HOURLY, run_count=3)

    assert list(ScheduledJob.objects.filter(FIRED_ONE_OFF)) == [fired]


@pytest.mark.parametrize(("days", "cron"), [([1], "30 9 * * 1"), ([1, 4], "30 9 * * 1,4"), ([0, 6], "30 9 * * 0,6")])
def test_weekly_cron_uses_days_of_week(days, cron):
    job = ScheduledJob(frequency=Frequency.WEEKLY, time=time(9, 30), days_of_week=days)

    assert job.get_effective_cron() == cron


def _weekly_job(user, days):
    return ScheduledJob(
        user=user,
        name="n",
        prompt="p",
        repos=[{"repo_id": "a/b", "ref": ""}],
        frequency=Frequency.WEEKLY,
        time=time(9),
        days_of_week=days,
    )


@pytest.mark.django_db
def test_weekly_requires_a_day(member_user):
    with pytest.raises(ValidationError) as exc:
        _weekly_job(member_user, []).full_clean()

    assert exc.value.message_dict["days_of_week"] == ["Pick at least one day."]


@pytest.mark.django_db
@pytest.mark.parametrize("days", [[7], [-1], ["1"], [1, 1], [True], "1"])
def test_days_of_week_rejects_bad_values(member_user, days):
    with pytest.raises(ValidationError) as exc:
        _weekly_job(member_user, days).full_clean()

    assert "days_of_week" in exc.value.message_dict


@pytest.mark.django_db
def test_clean_sorts_days_of_week(member_user):
    job = _weekly_job(member_user, [4, 1])
    job.full_clean()

    assert job.days_of_week == [1, 4]


@pytest.mark.parametrize(
    ("days", "expected"),
    [
        ([1], "Weekly on Mon at 09:00"),
        ([1, 4], "Weekly on Mon, Thu at 09:00"),
        ([0, 1, 2, 3, 4, 5, 6], "Daily at 09:00"),
        ([1, 2, 3, 4, 5], "Weekdays at 09:00"),
        ([6, 0], "Weekly on Sat, Sun at 09:00"),
    ],
)
def test_weekly_frequency_summary(days, expected):
    job = ScheduledJob(frequency=Frequency.WEEKLY, time=time(9), days_of_week=days)

    assert job.frequency_summary == expected


@pytest.mark.django_db
def test_days_of_week_migration_sets_monday_on_weekly_rows(member_user):
    from importlib import import_module

    from django.apps import apps

    migration = import_module("schedules.migrations.0022_days_of_week")
    common = {"user": member_user, "prompt": "p", "repos": [{"repo_id": "a/b", "ref": ""}], "time": time(9)}
    weekly = ScheduledJob.objects.create(name="w", frequency=Frequency.WEEKLY, **common)
    daily = ScheduledJob.objects.create(name="d", frequency=Frequency.DAILY, **common)
    template = ScheduleTemplate.objects.create(name="t", prompt="p", frequency=Frequency.WEEKLY, time=time(9))

    migration.weekly_on_mondays(apps, None)

    weekly.refresh_from_db()
    daily.refresh_from_db()
    template.refresh_from_db()
    assert (weekly.days_of_week, daily.days_of_week, template.days_of_week) == ([1], [], [1])


@pytest.mark.parametrize(
    ("fields", "paused"),
    [
        ({"is_enabled": False}, True),
        ({"is_enabled": True}, False),
        ({"is_enabled": False, "frequency": Frequency.ONCE, "run_count": 1}, False),
        ({"is_enabled": False, "frequency": Frequency.ONCE, "failing_since": datetime(2026, 12, 1, tzinfo=UTC)}, False),
    ],
)
def test_is_paused_leaves_out_fired_and_failing_one_offs(fields, paused):
    assert ScheduledJob(**({"frequency": Frequency.DAILY} | fields)).is_paused is paused


BERLIN = ZoneInfo("Europe/Berlin")


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


def _set_zone(time_zone: str) -> None:
    SiteConfiguration.objects.update_or_create(pk=1, defaults={"time_zone": time_zone})


def _armed(user, **fields) -> ScheduledJob:
    defaults = {
        "name": "daily",
        "prompt": "p",
        "repos": [{"repo_id": "x/y", "ref": ""}],
        "frequency": Frequency.DAILY,
        "time": time(9),
        "is_enabled": True,
        "next_run_at": _utc(2026, 12, 11, 9),
        "time_zone": "Europe/Lisbon",
    }
    return ScheduledJob.objects.create(user=user, **(defaults | fields))


def _once(user, **fields) -> ScheduledJob:
    run_at = _utc(2027, 1, 10, 10)
    return _armed(
        user, **({"frequency": Frequency.ONCE, "time": None, "run_at": run_at, "next_run_at": run_at} | fields)
    )


@pytest.mark.django_db
class TestTimeZone:
    def test_a_recurring_schedule_computes_its_next_run_in_the_instance_time_zone(self, member_user, monkeypatch):
        monkeypatch.setenv("DAIV_TIME_ZONE", "Europe/Berlin")
        schedule = _armed(member_user, next_run_at=None, time_zone="")

        schedule.compute_next_run(after=_utc(2026, 12, 10, 8))

        assert (schedule.next_run_at, schedule.time_zone) == (_utc(2026, 12, 11, 8), "Europe/Berlin")

    @pytest.mark.parametrize("set_in", ["configuration", "environment"])
    def test_a_new_zone_moves_an_armed_schedule_to_its_clock_time_there(self, member_user, monkeypatch, set_in):
        if set_in == "configuration":
            _set_zone("Europe/Berlin")
        else:
            monkeypatch.setenv("DAIV_TIME_ZONE", "Europe/Berlin")
        schedule = _armed(member_user)

        ScheduledJob.objects.follow_time_zone(_utc(2026, 12, 10, 12))

        schedule.refresh_from_db()
        assert (schedule.next_run_at, schedule.time_zone) == (_utc(2026, 12, 11, 8), "Europe/Berlin")

    def test_a_schedule_saved_in_the_new_zone_is_not_moved_again(self, member_user):
        _set_zone("Europe/Berlin")
        saved_in_berlin = _once(member_user, name="berlin", run_at=_utc(2027, 1, 10, 9), time_zone="Europe/Berlin")
        saved_in_lisbon = _once(member_user, name="lisbon")

        ScheduledJob.objects.follow_time_zone(_utc(2027, 1, 9, 12))
        ScheduledJob.objects.follow_time_zone(_utc(2027, 1, 9, 12, 1))

        saved_in_berlin.refresh_from_db()
        saved_in_lisbon.refresh_from_db()
        assert saved_in_berlin.run_at == saved_in_lisbon.run_at == _utc(2027, 1, 10, 9)

    def test_a_westward_change_does_not_run_a_schedule_twice_in_a_day(self, member_user):
        schedule = _armed(
            member_user, last_run_at=_utc(2026, 12, 10, 8), next_run_at=_utc(2026, 12, 11, 8), time_zone="Europe/Berlin"
        )

        ScheduledJob.objects.follow_time_zone(_utc(2026, 12, 10, 8, 30))

        schedule.refresh_from_db()
        assert schedule.next_run_at == _utc(2026, 12, 11, 9)

    def test_two_changes_westward_do_not_run_a_schedule_twice_in_a_day(self, member_user):
        schedule = _armed(member_user, last_run_at=_utc(2026, 12, 10, 9))

        _set_zone("America/New_York")
        ScheduledJob.objects.follow_time_zone(_utc(2026, 12, 10, 9, 10))
        _set_zone("America/Los_Angeles")
        ScheduledJob.objects.follow_time_zone(_utc(2026, 12, 10, 9, 40))

        schedule.refresh_from_db()
        assert schedule.next_run_at == _utc(2026, 12, 11, 17)

    def test_a_paused_recurring_schedule_is_left_to_compute_its_next_run_when_it_resumes(self, member_user):
        _set_zone("Europe/Berlin")
        schedule = _armed(member_user, is_enabled=False, next_run_at=None)

        ScheduledJob.objects.follow_time_zone(_utc(2026, 12, 10, 12))

        schedule.refresh_from_db()
        assert (schedule.next_run_at, schedule.time_zone) == (None, "Europe/Berlin")

    def test_a_paused_one_off_keeps_its_clock_time_and_stays_unarmed(self, member_user):
        _set_zone("Europe/Berlin")
        schedule = _once(member_user, is_enabled=False, next_run_at=None)

        ScheduledJob.objects.follow_time_zone(_utc(2027, 1, 9, 12))

        schedule.refresh_from_db()
        assert schedule.run_at == _utc(2027, 1, 10, 9)
        assert timezone.localtime(schedule.run_at, BERLIN).time() == time(10)
        assert schedule.next_run_at is None

    def test_an_overdue_schedule_keeps_its_catch_up_run_then_runs_in_the_new_zone(self, member_user, monkeypatch):
        monkeypatch.setenv("DAIV_TIME_ZONE", "Europe/Berlin")
        now = _utc(2026, 12, 11, 9, 5)
        schedule = _armed(member_user)

        ScheduledJob.objects.follow_time_zone(now)

        schedule.refresh_from_db()
        assert (schedule.next_run_at, schedule.time_zone) == (_utc(2026, 12, 11, 9), "Europe/Berlin")
        schedule.advance_after_dispatch(after=now)
        assert schedule.next_run_at == _utc(2026, 12, 12, 8)

    @pytest.mark.parametrize("now", [_utc(2027, 1, 10, 8), _utc(2027, 1, 10, 9, 30)])
    def test_a_one_off_keeps_its_clock_time_and_a_passed_one_is_due(self, member_user, now):
        _set_zone("Europe/Berlin")
        schedule = _once(member_user)

        ScheduledJob.objects.follow_time_zone(now)

        schedule.refresh_from_db()
        assert schedule.run_at == schedule.next_run_at == _utc(2027, 1, 10, 9)

    def test_a_one_off_that_ran_is_left_alone(self, member_user):
        _set_zone("Europe/Berlin")
        schedule = _once(member_user, is_enabled=False, next_run_at=None, run_count=1)

        ScheduledJob.objects.follow_time_zone(_utc(2027, 1, 9, 12))

        schedule.refresh_from_db()
        assert schedule.run_at == _utc(2027, 1, 10, 10)

    def test_a_one_off_set_to_an_exact_moment_keeps_it(self, member_user):
        _set_zone("Europe/Berlin")
        schedule = _once(member_user, time_zone="")

        ScheduledJob.objects.follow_time_zone(_utc(2027, 1, 9, 12))

        schedule.refresh_from_db()
        assert schedule.run_at == schedule.next_run_at == _utc(2027, 1, 10, 10)

    @pytest.mark.parametrize("zone", ["Europe/Berlin", None])
    def test_an_unchanged_zone_reads_two_rows_and_moves_nothing(self, member_user, django_assert_num_queries, zone):
        if zone:
            _set_zone(zone)
        schedule = _armed(member_user, time_zone=zone or "Europe/Lisbon")
        modified = schedule.modified

        with django_assert_num_queries(2):
            ScheduledJob.objects.follow_time_zone(_utc(2026, 12, 10, 12))

        schedule.refresh_from_db()
        assert (schedule.next_run_at, schedule.modified) == (_utc(2026, 12, 11, 9), modified)

    def test_without_a_row_the_default_zone_creates_none(self, member_user):
        _armed(member_user)

        ScheduledJob.objects.follow_time_zone(_utc(2026, 12, 10, 12))

        assert not SiteConfiguration.objects.exists()

    @pytest.mark.parametrize(
        "fields",
        [{"frequency": Frequency.CUSTOM, "time": None, "cron_expression": "61 * * * *"}, {"time_zone": "Mars/Olympus"}],
    )
    def test_a_schedule_that_cannot_move_keeps_its_next_run_once_and_the_others_still_move(
        self, member_user, caplog, fields
    ):
        _set_zone("Europe/Berlin")
        broken = _armed(member_user, name="broken", **fields)
        schedule = _armed(member_user)

        ScheduledJob.objects.follow_time_zone(_utc(2026, 12, 10, 12))

        broken.refresh_from_db()
        schedule.refresh_from_db()
        assert (broken.next_run_at, broken.time_zone) == (_utc(2026, 12, 11, 9), "Europe/Berlin")
        assert schedule.next_run_at == _utc(2026, 12, 11, 8)
        assert f"Could not move scheduled job pk={broken.pk}" in caplog.text
