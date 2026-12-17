from datetime import time

from django.core.exceptions import ValidationError
from django.db import IntegrityError

import pytest

from schedules.models import Frequency, Intent, ScheduleTemplate


@pytest.mark.django_db
class TestScheduleTemplateClean:
    def _make(self, **overrides):
        defaults = {
            "name": "Nightly scan",
            "prompt": "Scan the repo for issues.",
            "repos": [{"repo_id": "owner/repo", "ref": ""}],
            "frequency": Frequency.DAILY,
            "time": time(2, 0),
        }
        defaults.update(overrides)
        return ScheduleTemplate(**defaults)

    def test_daily_requires_time(self):
        tpl = self._make(time=None)
        with pytest.raises(ValidationError) as exc:
            tpl.full_clean()
        assert "time" in exc.value.message_dict

    def test_custom_requires_cron(self):
        tpl = self._make(frequency=Frequency.CUSTOM, cron_expression="", time=None)
        with pytest.raises(ValidationError) as exc:
            tpl.full_clean()
        assert "cron_expression" in exc.value.message_dict

    def test_custom_rejects_invalid_cron(self):
        tpl = self._make(frequency=Frequency.CUSTOM, cron_expression="not a cron", time=None)
        with pytest.raises(ValidationError) as exc:
            tpl.full_clean()
        assert "cron_expression" in exc.value.message_dict

    def test_hourly_does_not_require_time(self):
        tpl = self._make(frequency=Frequency.HOURLY, time=None)
        tpl.full_clean()

    def test_repos_optional(self):
        tpl = self._make(repos=[])
        tpl.full_clean()

    def test_repos_over_the_hand_off_limit_are_refused_naming_it(self, monkeypatch):
        monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", "3")
        tpl = self._make(repos=[{"repo_id": f"owner/r{i}", "ref": ""} for i in range(4)])

        with pytest.raises(ValidationError) as exc:
            tpl.full_clean()

        assert exc.value.message_dict["repos"] == ["At most 3 repositories allowed per submission."]

    def test_repos_rejects_malformed_shape(self):
        tpl = self._make(repos=[{"repo_id": ""}])
        with pytest.raises(ValidationError) as exc:
            tpl.full_clean()
        assert "repos" in exc.value.message_dict

    def test_valid_daily_template(self):
        tpl = self._make()
        tpl.full_clean()


class TestScheduleTemplateFrequencySummary:
    """`ScheduleTemplate.frequency_summary` renders a one-line human cadence."""

    def _make(self, **overrides):
        defaults = {"name": "Sample", "prompt": "Do work.", "frequency": Frequency.DAILY, "time": time(9, 0)}
        defaults.update(overrides)
        return ScheduleTemplate(**defaults)

    def test_hourly_returns_every_hour(self):
        tpl = self._make(frequency=Frequency.HOURLY, time=None)
        assert tpl.frequency_summary == "Every hour"

    def test_custom_embeds_cron(self):
        tpl = self._make(frequency=Frequency.CUSTOM, cron_expression="0 */6 * * *", time=None)
        assert tpl.frequency_summary == "Custom: 0 */6 * * *"

    def test_daily_with_time(self):
        tpl = self._make(frequency=Frequency.DAILY, time=time(9, 30))
        assert tpl.frequency_summary == "Daily at 09:30"

    def test_weekly_with_time(self):
        tpl = self._make(frequency=Frequency.WEEKLY, time=time(8, 0))
        assert tpl.frequency_summary == "Weekly at 08:00"

    def test_weekdays_with_time(self):
        tpl = self._make(frequency=Frequency.WEEKDAYS, time=time(18, 0))
        assert tpl.frequency_summary == "Weekdays at 18:00"

    def test_daily_without_time_falls_back_to_label(self):
        # Defensive branch: clean() normally forbids this, but the summary
        # should never raise on a partially-constructed instance.
        tpl = self._make(frequency=Frequency.DAILY, time=None)
        assert tpl.frequency_summary == "Daily"


@pytest.mark.django_db
def test_once_template_frequency_summary_prompts_for_date():
    tpl = ScheduleTemplate.objects.create(name="oneoff-tpl", prompt="p", frequency=Frequency.ONCE)
    assert tpl.frequency_summary == "Once (pick a date)"


class TestScheduleTemplateReposSummary:
    """`ScheduleTemplate.repos_summary` renders a one-line summary of default repos."""

    def _make(self, **overrides):
        defaults = {"name": "Sample", "prompt": "Do work.", "frequency": Frequency.DAILY, "time": time(9, 0)}
        defaults.update(overrides)
        return ScheduleTemplate(**defaults)

    def test_empty_falls_back_to_any_repo(self):
        tpl = self._make(repos=[])
        assert tpl.repos_summary == "Any repo"

    def test_single_repo_no_ref(self):
        tpl = self._make(repos=[{"repo_id": "owner/repo", "ref": ""}])
        assert tpl.repos_summary == "owner/repo"

    def test_single_repo_with_ref(self):
        tpl = self._make(repos=[{"repo_id": "owner/repo", "ref": "main"}])
        assert tpl.repos_summary == "owner/repo @ main"

    def test_multiple_repos_truncates_with_counter(self):
        tpl = self._make(
            repos=[{"repo_id": "a/b", "ref": ""}, {"repo_id": "c/d", "ref": "dev"}, {"repo_id": "e/f", "ref": ""}]
        )
        assert tpl.repos_summary == "a/b +2 more"


@pytest.mark.django_db
class TestScheduleTemplateToPickerDict:
    """`ScheduleTemplate.to_picker_dict` returns the exact shape the gallery consumes."""

    def _make_tpl(self, **kwargs):
        defaults = {
            "name": "Nightly scan",
            "description": "Audit the codebase.",
            "prompt": "Scan for issues.",
            "repos": [{"repo_id": "owner/repo", "ref": "main"}],
            "frequency": Frequency.DAILY,
            "time": time(2, 0),
            "agent_model": "openrouter:anthropic/claude-opus-4.6",
            "agent_thinking_level": "high",
        }
        defaults.update(kwargs)
        return ScheduleTemplate.objects.create(**defaults)

    def test_keys(self):
        tpl = self._make_tpl()
        row = tpl.to_picker_dict()
        assert set(row.keys()) == {
            "id",
            "name",
            "description",
            "repos",
            "repos_summary",
            "frequency_display",
            "frequency_summary",
            "agent_model",
            "agent_model_display",
            "agent_thinking_level",
            "agent_thinking_level_display",
        }

    def test_excludes_prompt(self):
        tpl = self._make_tpl()
        assert "prompt" not in tpl.to_picker_dict()

    def test_values(self):
        tpl = self._make_tpl(name="Weekly audit", repos=[], agent_model="", agent_thinking_level="")
        row = tpl.to_picker_dict()
        assert row["id"] == tpl.id
        assert row["name"] == "Weekly audit"
        assert row["repos"] == []
        assert row["repos_summary"] == "Any repo"
        assert row["agent_model"] == ""
        assert row["agent_model_display"] == ""
        assert row["agent_thinking_level"] == ""
        assert row["agent_thinking_level_display"] == ""
        assert row["frequency_display"] == "Daily"
        assert row["frequency_summary"] == "Daily at 02:00"

    def test_display_strips_provider_prefix(self):
        tpl = self._make_tpl(agent_model="openrouter:anthropic/claude-opus-4.6", agent_thinking_level="high")
        row = tpl.to_picker_dict()
        assert row["agent_model_display"] == "claude-opus-4.6"
        assert row["agent_thinking_level_display"] == "High"

    def test_display_caps_long_model_name(self):
        from automation.picker.display import MODEL_NAME_MAX_LEN

        tpl = self._make_tpl(agent_model="openrouter:vendor/" + "x" * 50, agent_thinking_level="")
        row = tpl.to_picker_dict()
        assert row["agent_model_display"] == "x" * MODEL_NAME_MAX_LEN


@pytest.mark.django_db
class TestScheduleTemplateIntent:
    def _make(self, **overrides):
        defaults = {
            "name": "Nightly scan",
            "prompt": "Scan the repo for issues.",
            "repos": [{"repo_id": "owner/repo", "ref": ""}],
            "frequency": Frequency.DAILY,
            "time": time(2, 0),
        }
        defaults.update(overrides)
        return ScheduleTemplate.objects.create(**defaults)

    def test_defaults_to_watch_find(self):
        tpl = self._make()
        tpl.refresh_from_db()
        assert tpl.intent == Intent.WATCH_FIND

    def test_check_constraint_rejects_unknown_value(self):
        # ``create()`` bypasses ``full_clean``/``choices=`` validation; the DB constraint catches it.
        with pytest.raises(IntegrityError):
            self._make(intent="bogus")

    def test_to_schedule_kwargs_carries_intent(self):
        """template→job copy: the intent flows through the shared copy idiom."""
        tpl = self._make(intent=Intent.REPORT)
        assert tpl.to_schedule_kwargs()["intent"] == Intent.REPORT


def test_template_copies_days_of_week():
    tpl = ScheduleTemplate(frequency=Frequency.WEEKLY, time=time(9), days_of_week=[2, 5])

    assert tpl.to_schedule_kwargs()["days_of_week"] == [2, 5]


def test_template_picker_fields_include_days_of_week():
    assert "days_of_week" in ScheduleTemplate.PICKER_FIELDS
