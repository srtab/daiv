from django import forms

from sessions.forms import AgentRunFieldsMixin, RepoListField

from accounts.models import User
from schedules.models import WEEKDAY_CHOICES, ScheduledJob, ScheduleTemplate
from schedules.services import clear_irrelevant_frequency_fields as _clear_irrelevant_frequency_fields
from schedules.services import compute_next_run_or_raise


class DaysOfWeekField(forms.TypedMultipleChoiceField):
    """The Weekly day chips: cron weekdays, sorted and unique."""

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
        widgets = {"subscribers": forms.SelectMultiple(attrs={"class": "hidden"})}

    def __init__(self, *args, owner=None, **kwargs):
        super().__init__(*args, owner=owner, **kwargs)
        if "subscribers" in self.fields:
            qs = User.objects.filter(is_active=True)
            if owner is not None:
                qs = qs.exclude(pk=owner.pk)
            self.fields["subscribers"].queryset = qs
            self.fields["subscribers"].required = False

    def clean(self):
        return _clear_irrelevant_frequency_fields(super().clean())

    def save(self, commit: bool = True) -> ScheduledJob:
        instance = super().save(commit=False)
        instance.mcp_overrides = self.cleaned_data.get("mcp_overrides", {})
        compute_next_run_or_raise(instance)
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class ScheduledJobUpdateForm(ScheduledJobCreateForm):
    """Form for editing an existing schedule. Adds ``is_enabled`` toggle."""

    class Meta(ScheduledJobCreateForm.Meta):
        fields = [*ScheduledJobCreateForm.Meta.fields, "is_enabled"]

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

    def clean(self):
        return _clear_irrelevant_frequency_fields(super().clean())
