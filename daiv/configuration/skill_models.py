"""The models of a skill and of the subagents it ships: what is set, and what serves while nothing usable is."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any, Literal

from django.utils.translation import gettext

from skills.services import skill_subagents

from automation.picker.forms import model_spec_error
from configuration.forms import ModelEntriesForm, ModelEntry
from core.model_choice import EMPTY_CHOICE, ModelChoice
from core.models import SiteConfiguration
from core.site_settings import site_settings
from core.utils import short_model_name

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from django_stubs_ext import StrOrPromise
    from skills.pages import SkillPage

SKILL_MODELS_FIELD = "agent_skill_models"
SUBAGENT_MODELS_FIELD = "agent_subagent_models"


def _is_usable(spec: str) -> bool:
    return bool(spec) and model_spec_error(spec) is None


@dataclass(frozen=True)
class FallbackModel:
    """What serves while no usable model is chosen: the one its file declares, for a subagent the skill's, for a
    plugin's skill the site's, else the run's. ``spec`` is empty for the run's, which differs from run to run."""

    source: Literal["file", "skill", "site", "run"]
    spec: str = ""
    thinking_level: str = ""

    @classmethod
    def of(cls, declared: ModelChoice, inherited: ModelChoice = EMPTY_CHOICE) -> FallbackModel:
        level = declared.over(inherited).thinking_level
        if _is_usable(declared.model):
            return cls("file", declared.model, level)
        if _is_usable(inherited.model):
            return cls("skill", inherited.model, level)
        return cls("run", "", level)

    @classmethod
    def of_plugin_skill(cls, name: str) -> FallbackModel:
        """For the skill or command of a plugin with the full ``name``: DAIV reads no model from its file."""
        entry = site_settings.agent_skill_models.get(name, EMPTY_CHOICE)
        if _is_usable(entry.model):
            return cls("site", entry.model, entry.thinking_level)
        return cls("run", "", entry.thinking_level)

    @property
    def model_name(self) -> str:
        return short_model_name(self.spec)

    @property
    def label(self) -> str:
        """On the picker's button."""
        if self.source in ("file", "site"):
            return self.model_name
        return gettext("Skill’s: %(model)s") % {"model": self.model_name} if self.spec else gettext("The run’s model")

    @property
    def option(self) -> str:
        """In the picker's list, for choosing none."""
        if self.source == "file":
            return gettext("Use the file’s model · %(model)s") % {"model": self.model_name}
        if self.source == "site":
            return gettext("Use the site’s model · %(model)s") % {"model": self.model_name}
        return gettext("Use the skill’s model") if self.source == "skill" else gettext("Use the run’s model")

    @property
    def name(self) -> str:
        """Within a sentence."""
        if self.source in ("file", "site"):
            return self.model_name
        return gettext("the skill’s model") if self.source == "skill" else gettext("the run’s model")

    def notice_in_place_of(self, spec: str, *, kind: Literal["skill", "command", "subagent"] = "skill") -> str:
        """That ``spec``, the chosen model of a ``kind``, can't be used any more."""
        match kind:
            case "subagent":
                text = gettext("%(model)s is no longer available. This detector uses %(next)s until you pick another.")
            case "command":
                text = gettext("%(model)s is no longer available. This command uses %(next)s until you pick another.")
            case _:
                text = gettext("%(model)s is no longer available. This skill uses %(next)s until you pick another.")
        return text % {"model": short_model_name(spec), "next": self.name}


class SkillModels:
    """The site's model entries for ``page``'s skill and the subagents it ships."""

    def __init__(self, page: SkillPage) -> None:
        self._page = page

    @cached_property
    def fallback(self) -> FallbackModel:
        return FallbackModel.of(self._page.declared_choice)

    @property
    def subtitle(self) -> str:
        if self._page.has_models_tab:
            return gettext("The skill, and every detector without a model of its own")
        return gettext("Every run that uses this skill")

    @cached_property
    def entries(self) -> list[ModelEntry]:
        """The skill's own, then one per subagent."""
        page = self._page
        return [
            self._entry(SKILL_MODELS_FIELD, page.name, page.skill.summary, self.fallback, self.subtitle),
            *(
                self._entry(
                    SUBAGENT_MODELS_FIELD,
                    subagent.name,
                    subagent.summary,
                    self._subagent_fallbacks[subagent.name],
                    gettext("Only %(detector)s, in every run") % {"detector": subagent.name},
                )
                for subagent in skill_subagents(page.name)
            ),
        ]

    @cached_property
    def _subagent_fallbacks(self) -> dict[str, FallbackModel]:
        return {
            subagent.name: FallbackModel.of(subagent.choice, self._skill_choice)
            for subagent in skill_subagents(self._page.name)
        }

    def form(self, data: Mapping[str, Any] | None = None, *, recent_models: Sequence[str] = ()) -> ModelEntriesForm:
        """``recent_models`` are for its pickers, when it is shown."""
        return ModelEntriesForm(
            self.entries, data, stored=SiteConfiguration.objects.get_instance(), recent_models=recent_models
        )

    def rows(self, form: ModelEntriesForm) -> list[dict[str, Any]]:
        """The rows of ``form``, each stale one with what serves instead."""
        fallbacks = [self.fallback, *self._subagent_fallbacks.values()]
        return [
            {
                **row,
                "stale": row["stale"]
                and fallback.notice_in_place_of(
                    row["field"].initial, kind="skill" if fallback is self.fallback else "subagent"
                ),
            }
            for row, fallback in zip(form.rows, fallbacks, strict=True)
        ]

    @property
    def lock_notice(self) -> str:
        """Which environment variables fix which of these models; empty when none does."""
        locked = {
            site_field: site_settings.get_env_var_name(site_field)
            for site_field in dict.fromkeys(entry.site_field for entry in self.entries)
            if site_settings.is_env_locked(site_field)
        }
        if len(locked) > 1:
            text = gettext("The server’s settings fix these models. To edit them here, unset %(variables)s.")
            return text % {"variables": ", ".join(locked.values())}
        if variable := locked.get(SKILL_MODELS_FIELD):
            text = gettext("The server’s settings fix the skill’s model. To edit it here, unset %(variable)s.")
            return text % {"variable": variable}
        if variable := locked.get(SUBAGENT_MODELS_FIELD):
            text = gettext("The server’s settings fix the detectors’ models. To edit them here, unset %(variable)s.")
            return text % {"variable": variable}
        return ""

    @cached_property
    def _skill_choice(self) -> ModelChoice:
        """What the skill itself runs on, which its subagents inherit: a chosen model that can't be used counts as
        none."""
        chosen = self._page.skill.chosen(site_settings.agent_skill_models)
        level = chosen.over(self._page.declared_choice).thinking_level
        return ModelChoice(chosen.model if _is_usable(chosen.model) else self.fallback.spec, level)

    @staticmethod
    def _entry(
        site_field: str, name: str, help_text: StrOrPromise, fallback: FallbackModel, subtitle: str
    ) -> ModelEntry:
        return ModelEntry(
            site_field,
            name,
            name,
            help_text,
            default_label=fallback.label,
            default_thinking=fallback.thinking_level,
            unset_label=fallback.option,
            subtitle=subtitle,
        )
