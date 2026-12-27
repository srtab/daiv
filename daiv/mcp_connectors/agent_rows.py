"""The Agents tab of a plugin's page: the model DAIV runs each agent on, and the tools it allows it."""

from __future__ import annotations

from functools import cache
from typing import TYPE_CHECKING, Self

from plugins.agents import PluginAgent

from automation.agent.agent_settings import resolve_plugin_agent_models
from automation.agent.plugin_agents import AgentTools
from automation.agent.validators import is_usable_default
from automation.picker.display import display_model_name
from codebase.repo_config import RepositoryConfig
from core.site_settings import site_settings

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from plugins.manifest import Part

    from automation.agent.plugin_agents import AgentModels


class AgentRow:
    """One agent, on a site whose repositories set no model of their own.

    Args:
        part: The agent.
        models: What the agents run on; this one runs on the run's model when it can use none of its own.
        is_usable: Whether a run could use a model.
    """

    def __init__(self, part: Part, models: AgentModels, is_usable: Callable[[str], bool]) -> None:
        agent = part.agent or PluginAgent()
        self.kind = part.kind
        self.name = part.name
        self.description = part.description
        self.asked_model = agent.model
        self.model = display_model_name(next(filter(is_usable, models.specs(part.name, agent.model)), ""))
        self.tools = AgentTools(agent)

    @classmethod
    def all_of(cls, parts: Iterable[Part]) -> list[Self]:
        models = resolve_plugin_agent_models(site=site_settings.snapshot(), repo=RepositoryConfig())
        is_usable = cache(is_usable_default)
        return [cls(part, models, is_usable) for part in parts]
