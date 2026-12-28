from __future__ import annotations

from typing import NamedTuple

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext as _

from sessions.forms import AgentRunFieldsMixin, RepoListField

from accounts.models import User
from schedules.cadence import cadence_preview
from schedules.models import (
    WEEKDAY_CHOICES,
    Frequency,
    ScheduledJob,
    ScheduleTemplate,
    _validate_frequency_fields,
    weekday_abbr,
)
from schedules.services import clear_irrelevant_frequency_fields as _clear_irrelevant_frequency_fields
from schedules.services import compute_next_run_or_raise

TIME_INPUT = forms.TimeInput(format="%H:%M", attrs={"type": "time", "class": "schedule-cadence__input"})
RUN_AT_INPUT = forms.DateTimeInput(
    format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local", "class": "schedule-cadence__input", ":min": "nowMin"}
)


class DayChip(NamedTuple):
    value: int
    abbr: str
    name: str
    checked: bool


class DaysOfWeekBoundField(forms.BoundField):
    @property
    def chips(self) -> list[DayChip]:
        """One chip per weekday, Monday first; a form not yet submitted starts on Monday when no day is saved."""
        on = {str(day) for day in self.value() or []}
        if not on and not self.form.is_bound:
            on = {"1"}
        return [DayChip(value, weekday_abbr(value), str(name), str(value) in on) for value, name in WEEKDAY_CHOICES]


class DaysOfWeekField(forms.TypedMultipleChoiceField):
    """The Weekly day chips: cron weekdays, sorted and unique."""

    bound_field_class = DaysOfWeekBoundField

    def __init__(self, **kwargs):
        super().__init__(choices=WEEKDAY_CHOICES, coerce=int, required=False, **kwargs)

    def clean(self, value):
        return sorted(set(super().clean(value)))


class ScheduledJobCreateForm(AgentRunFieldsMixin, forms.ModelForm):
    """Form for creating a new schedule. Excludes ``is_enabled`` since new schedules are always enabled."""

    days_of_week = DaysOfWeekField()

    class Meta:
        model = ScheduledJob
        # ``sandbox_environment`` is declared on ``AgentRunFieldsMixin`` and must be listed
        # here so ModelForm's save() persists it onto the ScheduledJob instance.
        fields = [
            "name",
            "prompt",
            "repos",
            "frequency",
            "cron_expression",
            "time",
            "days_of_week",
            "run_at",
            "agent_model",
            "agent_thinking_level",
            "muted",
            "intent",
            "subscribers",
            "sandbox_environment",
        ]
        widgets = {
            "subscribers": forms.SelectMultiple(attrs={"class": "hidden"}),
            "time": TIME_INPUT,
            "run_at": RUN_AT_INPUT,
        }
        help_texts = {"time": "", "run_at": ""}

    def __init__(self, *args, owner=None, **kwargs):
        super().__init__(*args, owner=owner, **kwargs)
        self.owner = owner
        if "subscribers" in self.fields:
            qs = User.objects.people().filter(is_active=True)
            if owner is not None:
                qs = qs.exclude(pk=owner.pk)
            self.fields["subscribers"].queryset = qs  # ty: ignore[missing-attribute]
            self.fields["subscribers"].required = False

    def clean_subscribers(self):
        """A service account's runs reach the subscribers on its page, so its schedule takes none."""
        subscribers = self.cleaned_data["subscribers"]
        if subscribers and self.owner is not None and self.owner.is_service_account:
            raise ValidationError(
                _(
                    "{account}'s runs reach the subscribers on {account}'s page, so its schedules take no subscribers."
                ).format(account=self.owner.name)
            )
        return subscribers

    def clean(self):
        return _clear_irrelevant_frequency_fields(super().clean())

    def save(self, commit: bool = True) -> ScheduledJob:
        instance = super().save(commit=False)
        instance.mcp_overrides = self.cleaned_data.get("mcp_overrides", {})
        instance.plugin_overrides = self.cleaned_data.get("plugin_overrides", {})
        instance.time_zone = timezone.get_current_timezone_name()
        compute_next_run_or_raise(instance)
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class ScheduledJobUpdateForm(ScheduledJobCreateForm):
    """Form for editing an existing schedule. Pause and resume are their own action, so saving never changes them."""

    def clean(self):
        # ``self.instance`` still holds the stored values here: the posted ones land on it after ``clean()``.
        if self.instance.is_fired_one_off:
            raise ValidationError(_("This schedule already ran once. Duplicate it to run it again."))
        return super().clean()

    def save(self, commit: bool = True) -> ScheduledJob:
        # The recorded failure was for the old repositories; the next scheduled run re-checks the new ones.
        if "repos" in self.changed_data:
            self.instance.clear_dispatch_failure()
        return super().save(commit=commit)


class ScheduleTemplateForm(forms.ModelForm):
    """Admin form for creating/editing schedule templates."""

    repos = RepoListField(required=False)
    days_of_week = DaysOfWeekField()

    class Meta:
        model = ScheduleTemplate
        fields = [
            "name",
            "description",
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
        ]
        widgets = {"time": TIME_INPUT}
        help_texts = {"time": ""}

    def clean(self):
        return _clear_irrelevant_frequency_fields(super().clean())  # ty: ignore[invalid-argument-type]


class CadenceForm(forms.Form):
    """The Schedule card's fields alone, for the next-runs preview of an unsaved edit."""

    frequency = forms.ChoiceField(choices=Frequency.choices)
    time = forms.TimeField(required=False)
    days_of_week = DaysOfWeekField()
    cron_expression = forms.CharField(required=False, max_length=100)
    run_at = forms.DateTimeField(required=False)

    def clean(self):
        cleaned_data = _clear_irrelevant_frequency_fields(super().clean())  # ty: ignore[invalid-argument-type]
        if "frequency" in cleaned_data:
            try:
                _validate_frequency_fields(
                    frequency=cleaned_data["frequency"],
                    cron_expression=cleaned_data.get("cron_expression", ""),
                    time=cleaned_data.get("time"),
                    days_of_week=cleaned_data.get("days_of_week", []),
                    run_at=cleaned_data.get("run_at"),
                    require_run_at=True,
                )
            except ValidationError as err:
                self.add_error(None, err)
        return cleaned_data

    @classmethod
    def from_form(cls, form: forms.BaseForm) -> CadenceForm:
        """The cadence ``form`` shows: what was posted, else its initial values."""
        return cls({name: form[name].value() for name in cls.base_fields})

    def schedule(self) -> ScheduledJob:
        """An unsaved schedule with only the cadence set."""
        return ScheduledJob(**{field: self.cleaned_data.get(field) for field in self.fields})

    def preview(self) -> dict:
        """The Next runs card and the summary chips for this cadence, or its first error."""
        if not self.is_valid():
            error = next(iter(self.errors.values()))[0]
            return {"next_runs": [], "countdown_text": "", "summary": None, "error": error}
        return cadence_preview(self.schedule())
