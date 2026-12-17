"""What the model picker (``automation/_agent_picker.html``) renders from."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from django.urls import reverse
from django.utils.translation import gettext as _

from automation.agent.model_spec import canonical_model_spec, parse_model_spec
from automation.picker.defaults import AgentDefault
from automation.picker.display import display_model_name, display_thinking_level
from core.models import THINKING_OFF, Provider, ThinkingLevelChoices

if TYPE_CHECKING:
    from collections.abc import Sequence

# The short list shows four, and leaves out the default's own model.
MAX_RECENT_MODELS = 5


def enabled_providers() -> list[Provider.Cached]:
    """The providers the picker offers, in ``sort_order`` then ``slug`` order."""
    return [row for row in Provider.get_cached_rows() if row.is_enabled]


def provider_label(row: Provider.Cached) -> str:
    return row.display_name or row.slug.replace("_", " ").title()


def provider_label_for(spec: str) -> str:
    """The label of the provider that serves ``spec``; empty when none does."""
    try:
        return provider_label(parse_model_spec(spec).row)
    except ValueError:
        return ""


@dataclass(frozen=True)
class AgentPicker:
    """One picker: the stored pick, the default it starts on and the models the person used last.

    ``model`` and ``thinking_level`` are empty while the person left them to the default. ``account`` is what the
    service account that owns a schedule sets, ahead of any repository's default. ``default_name`` names what serves
    where no one model does ("Run's model"), and ``default_label`` is its wording on the trigger when that differs.
    ``level_varies`` says that the level an unset field gets can differ from one repository to the next.
    """

    model: str = ""
    thinking_level: str = ""
    default: AgentDefault = field(default_factory=AgentDefault.for_site)
    account: AgentDefault | None = None
    default_name: str = ""
    default_label: str = ""
    level_varies: bool = False
    recent_models: Sequence[str] = ()
    is_admin: bool = False
    stale: bool | None = None
    field_name_model: str = "agent_model"
    field_name_thinking: str = "agent_thinking_level"
    with_effort: bool = True
    allow_off: bool = False

    @classmethod
    def for_form(cls, form: Any, **kwargs: Any) -> AgentPicker:
        """The pick ``form`` holds: what was posted, else its initial values."""
        return cls(
            model=str(form["agent_model"].value() or ""),
            thinking_level=str(form["agent_thinking_level"].value() or ""),
            **kwargs,
        )

    @property
    def spec(self) -> str:
        return canonical_model_spec(self.model)

    @property
    def is_stale(self) -> bool:
        """Whether the stored model can no longer be used: ``stale`` when the page knows, else no enabled provider
        serves it."""
        if self.stale is not None:
            return self.stale
        if not self.model:
            return False
        try:
            return not parse_model_spec(self.model).row.is_enabled
        except ValueError:
            return True

    @property
    def is_optional(self) -> bool:
        """Whether the field can be saved unset; a run needs a model from somewhere."""
        return self.default.source == "use"

    @property
    def is_unset(self) -> bool:
        return self.is_optional and not self.model

    @property
    def name(self) -> str:
        """The name on the trigger; the component keeps it current from there."""
        name = display_model_name(self.model or self.default.model)
        if self.model:
            return name
        unset = self.default_label or self.default_name or name
        return unset or (_("Per repository") if self.default.source == "each" else _("Pick a model"))

    @property
    def level_name(self) -> str:
        """The level on a locked trigger: the stored one, else the default's."""
        return self.level_names.get(self.thinking_level or self.default.thinking_level, "")

    @property
    def level_names(self) -> dict[str, str]:
        names = {level: display_thinking_level(level) for level in ThinkingLevelChoices.values}
        return {THINKING_OFF: _("Off"), **names}

    @property
    def providers(self) -> list[dict[str, str]]:
        return [{"slug": row.slug, "label": provider_label(row)} for row in enabled_providers()]

    @property
    def config(self) -> str:
        """The component's arguments as JSON, for an attribute Django escapes."""
        providers = self.providers
        return json.dumps({
            "catalogUrl": reverse("api:agent_models"),
            "defaultUrl": reverse("api:agent_default"),
            "providers": providers,
            "model": self.spec,
            "modelProvider": provider_label_for(self.model) if self.model else "",
            "thinkingLevel": self.thinking_level,
            "stale": self.is_stale,
            "default": self._default_config(self.default) | {"name": self.default_name, "label": self.default_label},
            "account": self._default_config(self.account) if self.account else None,
            "levelVaries": self.level_varies,
            "required": not self.is_optional,
            "recent": self._usable_recent({provider["slug"] for provider in providers}),
            "levels": [
                [level, name] for level, name in self.level_names.items() if self.allow_off or level != THINKING_OFF
            ],
            "labels": self._labels(),
        })

    @staticmethod
    def _default_config(default: AgentDefault) -> dict[str, Any]:
        return {
            "source": default.source,
            "model": default.model,
            "provider": provider_label_for(default.model) if default.model else "",
            "thinking_level": default.thinking_level,
            "usable": default.usable,
        }

    def _usable_recent(self, enabled: set[str]) -> list[str]:
        specs = dict.fromkeys(map(canonical_model_spec, self.recent_models))
        return [spec for spec in specs if spec.partition(":")[0] in enabled][:MAX_RECENT_MODELS]

    @staticmethod
    def _labels() -> dict[str, Any]:
        return {
            "sources": {
                "repository": _("Repository default"),
                "site": _("Site default"),
                "each": _("Each repository’s default"),
                "account": _("Account default"),
                "use": _("Use default"),
            },
            "setInRepository": _("Set in {repo}’s .daiv.yml"),
            "setByAdmin": _("Set by your admin"),
            "pick": _("Pick a model"),
            "perRepository": _("Per repository"),
            "trigger": _("Model, {name}"),
            "triggerWithLevel": _("Model, {name}, {level} effort"),
            "search": _("Search {count} models…"),
            "searchLoading": _("Search models…"),
            "recent": _("Recent"),
            "defaultLevel": _("Default: {level}"),
            "defaultLevelPerRepository": _("Default: per repository"),
            "exact": _("Use “{text}” as an exact name"),
            "exactOn": _("Use “{text}” on:"),
            "noMatch": _("No model matches “{text}”."),
            "noMatchExactOn": _("No model matches “{text}”. Use it as an exact name on:"),
            "catalogFailed": _("Couldn’t load the models."),
            "providerFailed": _("Couldn’t load {provider}’s models."),
            "noneReported": _("No models reported"),
            "unavailable": _("{model} on {provider} is no longer available. Pick another."),
            "unavailableModel": _("{model} is no longer available. Pick another."),
            "repositoryUnavailable": _("{repo} uses {model} on {provider}, which is not available. Pick another."),
            "repositoryUnavailableModel": _("{repo} uses {model}, which is not available. Pick another."),
            "pickFirst": _("Pick a model first. This site has no default."),
        }
