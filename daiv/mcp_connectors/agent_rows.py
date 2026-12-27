"""The Agents tab of a plugin's page: the model DAIV runs each agent on, and the tools it allows it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self

from plugins.agents import PluginAgent

from automation.agent.agent_settings import resolve_plugin_agent_models
from automation.agent.plugin_agents import AgentTools
from automation.agent.validators import is_usable_default
from automation.picker.display import display_model_name
from codebase.repo_config import RepositoryConfig
from core.model_choice import EMPTY_CHOICE
from core.site_settings import site_settings

if TYPE_CHECKING:
    from collections.abc import Iterable

    from plugins.manifest import Part


class AgentRow:
    """One agent, on a site whose repositories set no model of their own.

    Args:
        part: The agent.
        specs: The models a run would try for it, in order; it runs on the run's when none can be used.
    """

    def __init__(self, part: Part, specs: Iterable[str]) -> None:
        agent = part.agent or PluginAgent()
        self.kind = part.kind
        self.name = part.name
        self.description = part.description
        self.asked_model = agent.model
        self.model = display_model_name(next((spec for spec in specs if spec and is_usable_default(spec)), ""))
        self.tools = AgentTools(agent)

    @classmethod
    def all_of(cls, parts: Iterable[Part]) -> list[Self]:
        site = site_settings.snapshot()
        models = resolve_plugin_agent_models(site=site, repo=RepositoryConfig())
        return [
            cls(
                part,
                [
                    site.agent_subagent_models.get(part.name, EMPTY_CHOICE).model,
                    *(models.specs(part.agent.model) if part.agent else ()),
                ],
            )
            for part in parts
        ]
