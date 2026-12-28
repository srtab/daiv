"""The Model fact of a skill's page: the picker, and saving what it picks."""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils.translation import gettext

from configuration.skill_models import SKILL_MODELS_FIELD, SkillModels
from sessions.models import Session
from skills.services import SkillService

from automation.agent.model_spec import canonical_model_spec
from automation.picker.context import AgentPicker
from automation.picker.defaults import AgentDefault
from automation.picker.forms import model_spec_error, thinking_level_error
from core.model_choice import ModelChoice
from core.site_settings import site_settings

if TYPE_CHECKING:
    from skills.models import Skill
    from skills.pages import SkillPage


class SkillModelFact:
    """The model of ``page``'s skill, for whoever may choose it: a personal skill's own, or the site entry of a shared
    one's name."""

    def __init__(self, page: SkillPage) -> None:
        self.page = page
        self._site = SkillModels(page)
        self._fallback = self._site.fallback

    @property
    def is_shown(self) -> bool:
        return self.page.skill.lets_set_model(self.page.viewer)

    @property
    def is_on_tab(self) -> bool:
        """Whether the Models tab changes it, along with those of the subagents the skill ships."""
        return self.page.has_models_tab

    @property
    def tab_url(self) -> str:
        return reverse("skills:models", kwargs=self.page.skill.address)

    @property
    def save_url(self) -> str:
        return reverse("skills:model", kwargs=self.page.skill.address)

    @property
    def is_locked(self) -> bool:
        return not self.page.is_personal and site_settings.is_env_locked(SKILL_MODELS_FIELD)

    @property
    def lock_notice(self) -> str:
        return self._site.lock_notice if self.is_locked else ""

    @cached_property
    def choice(self) -> ModelChoice:
        chosen = self.page.skill.chosen(site_settings.agent_skill_models)
        return ModelChoice(canonical_model_spec(chosen.model), chosen.thinking_level)

    @cached_property
    def stale_notice(self) -> str:
        """That the chosen model can't be used any more; empty while it can."""
        if not self.choice.model or model_spec_error(self.choice.model) is None:
            return ""
        return self._fallback.notice_in_place_of(self.choice.model)

    @property
    def subtitle(self) -> str:
        if not self.page.is_personal:
            return self._site.subtitle
        if owner := self.page.other_owner:
            return gettext("This skill, in %(owner)s’s runs") % {"owner": owner}
        return gettext("This skill, in your runs")

    @cached_property
    def picker(self) -> AgentPicker:
        has_menu = not self.is_on_tab and not self.is_locked
        return AgentPicker(
            model=self.choice.model,
            thinking_level=self.choice.thinking_level,
            default=AgentDefault("use", canonical_model_spec(self._fallback.spec), self._fallback.thinking_level),
            default_name=self._fallback.label,
            unset_label=self._fallback.option,
            recent_models=Session.objects.recent_agent_models(self.page.viewer) if has_menu else (),
            is_admin=self.page.viewer.is_admin,
            stale=bool(self.stale_notice),
            field_name_model="model",
            field_name_thinking="thinking_level",
            allow_off=True,
        )

    def save(self, model: str, thinking_level: str) -> None:
        """Store the choice, both empty for none. Raises :class:`ValidationError` for a model or a level nobody can
        use, and ``Skill.DoesNotExist`` when the skill is gone."""
        if self.page.upload is not None and self.page.is_personal:
            self._save_own(self.page.upload, ModelChoice(canonical_model_spec(model.strip()), thinking_level.lower()))
        else:
            self._save_site_entry(model, thinking_level)

    def _save_own(self, skill: Skill, choice: ModelChoice) -> None:
        if choice.model and choice.model != self.choice.model and (error := model_spec_error(choice.model)):
            raise ValidationError(error)
        if error := thinking_level_error(choice.thinking_level):
            raise ValidationError(error)
        SkillService(self.page.viewer).set_model(skill, choice)

    def _save_site_entry(self, model: str, thinking_level: str) -> None:
        entry = self._site.entries[0]
        form = self._site.form({entry.field_name: model, entry.thinking_field_name: thinking_level})
        if not form.is_valid():
            raise ValidationError([error for errors in form.errors.values() for error in errors])
        form.save()
