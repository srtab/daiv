"""A run's configured skill and subagent models (``AgentSettings.skill_models`` / ``subagent_models``), and the
fallback models of its chain."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from automation.agent.base import get_model
from core.model_choice import EMPTY_CHOICE, ModelChoice
from core.models import THINKING_OFF
from core.models import ThinkingLevelChoices as ThinkingLevel

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from langchain.chat_models import BaseChatModel

    from automation.agent.agent_settings import ModelChain

logger = logging.getLogger("daiv.agent")

_reported: set[tuple[str, str]] = set()


def _log_unusable(target: str, spec: str, name: str) -> None:
    """Log the active exception at ERROR the first time this process sees ``target``'s ``spec`` fail to build, then
    at DEBUG: subagent and fallback models are built on every run, used or not."""
    level = logging.DEBUG if (target, spec) in _reported else logging.ERROR
    _reported.add((target, spec))
    logger.log(level, "Configured %s model '%s' for %s cannot be used", target, spec, name, exc_info=True)


@dataclass(eq=False)
class ConfiguredModels:
    """The ``target``'s ``entries`` by name, each spec built once per run and thinking level.

    An entry's level, then the declared one, then the inherited one, wins over ``chain``'s; ``"off"`` turns thinking
    off and ``""`` keeps the run's. A spec that cannot be built is logged at ERROR and never fails the run: the next
    model in line serves. So does a skill's spec once one of its calls failed (``call_failed``). The exception: a
    subagent's declared model is built uncached and may raise (see ``for_subagent``). Instances of one run may share
    ``builds``, so a spec and level both use is built once.
    """

    target: Literal["skill", "subagent", "fallback"]
    entries: Mapping[str, ModelChoice] = field(default_factory=dict)
    chain: ModelChain | None = None
    builds: dict[tuple[str, ThinkingLevel | None], BaseChatModel | None] = field(default_factory=dict, repr=False)

    @property
    def run_spec(self) -> str:
        return self.chain.names[0] if self.chain else ""

    def resolve_level(self, thinking_level: str) -> ThinkingLevel | None:
        """The level to build with: ``""`` is the run's, ``"off"`` is none."""
        if not thinking_level:
            return self.chain.thinking_level if self.chain else None
        return None if thinking_level == THINKING_OFF else ThinkingLevel(thinking_level)

    def build(self, spec: str, thinking_level: str = "", name: str = "the active skill") -> BaseChatModel | None:
        """``spec``'s model at ``thinking_level``, or ``None`` when it cannot be used; ``name`` is whose it is."""
        key = (spec, self.resolve_level(thinking_level))
        if key not in self.builds:
            try:
                self.builds[key] = get_model(model=spec, thinking_level=key[1])
            except Exception:
                # Safe to continue: the caller serves on the next model in line.
                _log_unusable(self.target, spec, name)
                self.builds[key] = None
        return self.builds[key]

    def fallbacks(self) -> list[BaseChatModel]:
        """``chain``'s fallback models at its fallback level, without those that cannot be built."""
        if self.chain is None:
            return []
        level = self.chain.fallback_thinking_level or THINKING_OFF
        built = [self.build(spec, level, "the run") for spec in self.chain.names[1:]]
        return [model for model in built if model is not None]

    def call_failed(self, spec: str, thinking_level: str, error: Exception) -> None:
        """Stop using ``spec`` at ``thinking_level`` for the rest of the run after ``error`` failed a call."""
        logger.error("Configured %s model '%s' failed a call", self.target, spec, exc_info=error)
        self.builds[(spec, self.resolve_level(thinking_level))] = None

    def entry(self, name: str) -> ModelChoice:
        """What the site or the repository sets for ``name``; empty when neither does."""
        return self.entries.get(name, EMPTY_CHOICE)

    def skill_choice(self, name: str, *choices: ModelChoice) -> ModelChoice:
        """Skill ``name``'s model and level: each that of the first of ``choices`` that sets one; a model that cannot be
        built is dropped (``""`` keeps the run's). An ``entry`` goes by name and was set for a shared or a repository's
        skill, so the caller leaves it out for a personal one."""
        level = next((choice.thinking_level for choice in choices if choice.thinking_level), "")
        for choice in choices:
            if choice.model and self.build(choice.model, level, name) is not None:
                return ModelChoice(model=choice.model, thinking_level=level)
        return ModelChoice(thinking_level=level)

    def for_subagent(
        self,
        name: str,
        declared: ModelChoice,
        run_model: BaseChatModel,
        *,
        inherited: ModelChoice = EMPTY_CHOICE,
        never_skip: bool = False,
    ) -> BaseChatModel:
        """Subagent ``name``'s model: its entry, else ``declared``, else ``inherited``, else the run's.

        The level is the entry's, else ``declared``'s, else ``inherited``'s, else the run's.
        With no entry, building ``declared``'s model raises as is, so the caller skips the subagent, unless
        ``never_skip``. A model that cannot be built never leaves the subagent out: the next in line serves.
        """
        entry = self.entry(name)
        level = entry.over(declared).over(inherited).thinking_level
        if entry.model and (built := self.build(entry.model, level, name)) is not None:
            return built
        if declared.model:
            try:
                return get_model(model=declared.model, thinking_level=self.resolve_level(level))
            except Exception:
                if not entry.model and not never_skip:
                    raise
                # Safe to continue: the next model in line serves. A warning: no operator chose this model.
                logger.warning("Subagent %s: its own model '%s' cannot be used", name, declared.model, exc_info=True)
        if inherited.model and (built := self.build(inherited.model, level, name)) is not None:
            return built
        return self._run_model(level, name, run_model)

    def for_plugin_subagent(self, name: str, specs: Iterable[str], run_model: BaseChatModel) -> BaseChatModel:
        """Plugin subagent ``name``'s model: the first of ``specs`` that can be built, else the run's. The level is its
        entry's, else the run's."""
        level = self.entry(name).thinking_level
        for spec in specs:
            if (built := self.build(spec, level, name)) is not None:
                return built
        return self._run_model(level, name, run_model)

    def _run_model(self, level: str, name: str, run_model: BaseChatModel) -> BaseChatModel:
        """The run's model, at ``level`` when there is one."""
        if not level or not self.run_spec:
            return run_model
        return self.build(self.run_spec, level, name) or run_model
