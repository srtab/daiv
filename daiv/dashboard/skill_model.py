"""The Model fact of a skill's page: the picker, and saving what it picks."""

from __future__ import annotations

from abc import ABC, abstractmethod
from functools import cached_property
from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils.translation import gettext

from configuration.skill_models import SKILL_MODELS_FIELD, FallbackModel, SkillModels
from plugins.services import PluginService
from sessions.models import Session
from skills.services import SkillService

from automation.agent.model_spec import canonical_model_spec
from automation.picker.context import AgentPicker
from automation.picker.defaults import AgentDefault
from automation.picker.forms import model_spec_error, thinking_level_error
from core.model_choice import ModelChoice
from core.site_settings import site_settings

if TYPE_CHECKING:
    from plugins.skill_pages import PluginSkillPage
    from skills.pages import SkillPage

    from accounts.models import User


class ModelFact(ABC):
    """The model of one skill, for whoever may choose it, as ``viewer`` reads it on its page."""

    viewer: User
    is_shown: bool
    """Whether the viewer may choose it."""
    fallback: FallbackModel
    is_command = False

    is_on_tab = False
    """Whether another tab changes it, at ``tab_url``."""
    tab_url = ""
    is_locked = False
    """Whether the server's settings fix it, as ``lock_notice`` says."""
    lock_notice = ""

    @property
    @abstractmethod
    def save_url(self) -> str: ...

    @property
    @abstractmethod
    def subtitle(self) -> str:
        """Which runs use it, in the picker's menu."""

    @property
    @abstractmethod
    def _stored(self) -> ModelChoice: ...

    @abstractmethod
    def save(self, model: str, thinking_level: str) -> None:
        """Store the choice, both empty for none. Raises :class:`ValidationError` for a model or a level nobody can
        use, and ``ObjectDoesNotExist`` when what holds it is gone."""

    @cached_property
    def choice(self) -> ModelChoice:
        return ModelChoice(canonical_model_spec(self._stored.model), self._stored.thinking_level)

    @cached_property
    def stale_notice(self) -> str:
        """That the chosen model can't be used any more; empty while it can."""
        if not self.choice.model or model_spec_error(self.choice.model) is None:
            return ""
        return self.fallback.notice_in_place_of(self.choice.model, kind="command" if self.is_command else "skill")

    @cached_property
    def picker(self) -> AgentPicker:
        has_menu = not self.is_on_tab and not self.is_locked
        return AgentPicker(
            model=self.choice.model,
            thinking_level=self.choice.thinking_level,
            default=AgentDefault("use", canonical_model_spec(self.fallback.spec), self.fallback.thinking_level),
            default_name=self.fallback.label,
            unset_label=self.fallback.option,
            recent_models=Session.objects.recent_agent_models(self.viewer) if has_menu else (),
            is_admin=self.viewer.is_admin,
            stale=bool(self.stale_notice),
            field_name_model="model",
            field_name_thinking="thinking_level",
            allow_off=True,
        )

    def _checked(self, model: str, thinking_level: str) -> ModelChoice:
        """The choice to store. The stored model passes though its provider is off, so its level can change."""
        choice = ModelChoice(canonical_model_spec(model.strip()), thinking_level.lower())
        if choice.model and choice.model != self.choice.model and (error := model_spec_error(choice.model)):
            raise ValidationError(error)
        if error := thinking_level_error(choice.thinking_level):
            raise ValidationError(error)
        return choice


class SkillModelFact(ModelFact):
    """The model of ``page``'s skill: a personal skill's own, or the site entry of a shared one's name."""

    def __init__(self, page: SkillPage) -> None:
        self.page = page
        self.viewer = page.viewer
        self._site = SkillModels(page)
        self.fallback = self._site.fallback
        self.is_shown = page.skill.lets_set_model(page.viewer)
        self.is_on_tab = page.has_models_tab
        self.tab_url = reverse("skills:models", kwargs=page.skill.address)
        self.is_locked = not page.is_personal and site_settings.is_env_locked(SKILL_MODELS_FIELD)

    @property
    def save_url(self) -> str:
        return reverse("skills:model", kwargs=self.page.skill.address)

    @property
    def lock_notice(self) -> str:
        return self._site.lock_notice if self.is_locked else ""

    @property
    def subtitle(self) -> str:
        if not self.page.is_personal:
            return self._site.subtitle
        if owner := self.page.other_owner:
            return gettext("This skill, in %(owner)s’s runs") % {"owner": owner}
        return gettext("This skill, in your runs")

    @property
    def _stored(self) -> ModelChoice:
        return self.page.skill.chosen(site_settings.agent_skill_models)

    def save(self, model: str, thinking_level: str) -> None:
        if self.page.upload is not None and self.page.is_personal:
            SkillService(self.viewer).set_model(self.page.upload, self._checked(model, thinking_level))
        else:
            self._save_site_entry(model, thinking_level)

    def _save_site_entry(self, model: str, thinking_level: str) -> None:
        entry = self._site.entries[0]
        form = self._site.form({entry.field_name: model, entry.thinking_field_name: thinking_level})
        if not form.is_valid():
            raise ValidationError([error for errors in form.errors.values() for error in errors])
        form.save()


class PluginSkillModelFact(ModelFact):
    """The model of ``page``'s plugin skill or command, which wins over the server's settings, so none lock it."""

    def __init__(self, page: PluginSkillPage) -> None:
        self.page = page
        self.viewer = page.viewer
        self.is_command = page.is_command
        self.is_shown = page.lets_set_model
        self.fallback = FallbackModel.of_plugin_skill(page.name)

    @property
    def save_url(self) -> str:
        return reverse("plugins:skill_model", kwargs=self.page.address.kwargs)

    @property
    def subtitle(self) -> str:
        names = {"owner": self.page.other_owner, "plugin": self.page.plugin.name}
        if not self.page.is_personal:
            if self.is_command:
                return gettext("This command, in every run that loads %(plugin)s") % names
            return gettext("This skill, in every run that loads %(plugin)s") % names
        if self.page.other_owner:
            if self.is_command:
                return gettext("This command, in %(owner)s’s runs") % names
            return gettext("This skill, in %(owner)s’s runs") % names
        return gettext("This command, in your runs") if self.is_command else gettext("This skill, in your runs")

    @property
    def _stored(self) -> ModelChoice:
        return self.page.choice

    def save(self, model: str, thinking_level: str) -> None:
        choice = self._checked(model, thinking_level)
        PluginService(self.viewer).set_skill_model(self.page.plugin, self.page.short_name, choice)
