from __future__ import annotations

import json
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, ClassVar

from plugins.conf import settings
from plugins.hooks import POST_TOOL_USE, PRE_TOOL_USE, SESSION_START, USER_PROMPT_SUBMIT

from automation.agent.constants import REPO_PATH
from automation.agent.hooks.answers import HookResult
from automation.agent.hooks.conditions import HookCondition
from automation.agent.hooks.replies import Stop
from automation.agent.hooks.texts import HookTexts

if TYPE_CHECKING:
    from collections.abc import Sequence

    from plugins.hooks import PluginHook
    from plugins.runs import RunPlugin

    from automation.agent.hooks.answers import HookAnswer
    from automation.agent.hooks.runner import HookOutcome
    from automation.agent.hooks.texts import HookText
    from automation.agent.hooks.tools import ToolCall


class SessionSource(StrEnum):
    """Why the hooks of ``SessionStart`` run."""

    STARTUP = "startup"
    CLEAR = "clear"
    COMPACT = "compact"


@dataclass(frozen=True)
class HookEvent(ABC):
    """Something in a run that its plugins' hooks run for.

    Args:
        thread_id: The session's thread.
        source: Why it happened, which its hooks' text is stored with; empty for all but ``SessionStart``.
    """

    name: ClassVar[str]
    thread_id: str
    source: str

    def as_json(self) -> bytes:
        """The hook's stdin, in Claude Code's fields. It names no person."""
        return json.dumps({
            "session_id": self.thread_id,
            "transcript_path": "",
            "cwd": REPO_PATH,
            "permission_mode": "default",
            "hook_event_name": self.name,
            **self._fields(),
        }).encode()

    @abstractmethod
    def _fields(self) -> dict[str, Any]:
        """The fields only this event has."""

    @property
    def names(self) -> tuple[str, ...]:
        """What a hook's matcher is compared with: the hook runs when one of them matches."""
        return (self.source,)

    def fits(self, hook: PluginHook) -> bool:
        """Whether a ``hook`` whose matcher matches runs, by its condition."""
        return True

    def texts(self, results: Sequence[tuple[RunPlugin, HookResult]], outcome: HookOutcome) -> list[HookText]:
        """What the agent is told of the ``results`` of its hooks, which came to ``outcome``, within the limits."""
        return HookTexts.cut(
            HookTexts.entry(plugin, result.text, source=str(self.source)) for plugin, result in results if result.text
        )

    @staticmethod
    @abstractmethod
    def limit(own: float | None) -> int:
        """How many seconds a hook may take whose own timeout is ``own``."""

    @abstractmethod
    def result(self, answer: HookAnswer, hook: PluginHook) -> HookResult:
        """What the ``answer`` of ``hook`` comes to.

        Raises :class:`~automation.agent.hooks.answers.HookFailedError` when the hook failed.
        """

    def failure(self, hook: PluginHook) -> HookResult:
        """What it comes to that ``hook`` failed."""
        return HookResult(stop=Stop.FAILED) if hook.blocks_on_failure else HookResult()

    @staticmethod
    def _capped(own: float | None, most: float) -> int:
        return math.ceil(min(own or most, most))


@dataclass(frozen=True)
class SessionStart(HookEvent):
    """The start of a session, or of what follows a ``/clear`` or a compaction.

    Args:
        source: Which of these it is.
    """

    source: SessionSource

    name = SESSION_START

    def _fields(self) -> dict[str, Any]:
        return {"source": self.source.value}

    @staticmethod
    def limit(own: float | None) -> int:
        return SessionStart._capped(
            own or settings.SESSION_START_HOOK_TIMEOUT_SECONDS, settings.SESSION_START_HOOK_MAX_SECONDS
        )

    def result(self, answer: HookAnswer, hook: PluginHook) -> HookResult:
        return HookResult(text=answer.session_text(hook))

    def failure(self, hook: PluginHook) -> HookResult:
        return HookResult()


@dataclass(frozen=True)
class UserPromptSubmit(HookEvent):
    """A message that a run brings, before the agent reads it.

    Args:
        prompt: The message's text.
    """

    source: str = field(default="", init=False)
    prompt: str

    name = USER_PROMPT_SUBMIT

    def _fields(self) -> dict[str, Any]:
        return {"prompt": self.prompt}

    @staticmethod
    def limit(own: float | None) -> int:
        return UserPromptSubmit._capped(own, settings.PROMPT_HOOK_MAX_SECONDS)

    def result(self, answer: HookAnswer, hook: PluginHook) -> HookResult:
        return answer.prompt_result(hook)


@dataclass(frozen=True)
class ToolHookEvent(HookEvent):
    """A tool call.

    Args:
        call: The call.
        call_id: Its id.
        agent_id: The id of the subagent that makes it; ``None`` for the main agent.
        agent_type: That subagent's name.
    """

    source: str = field(default="", init=False)
    call: ToolCall
    call_id: str
    agent_id: str | None = None
    agent_type: str = ""

    def _fields(self) -> dict[str, Any]:
        agent = {} if self.agent_id is None else {"agent_id": self.agent_id, "agent_type": self.agent_type}
        return {**agent, "tool_name": self.call.names[0], "tool_input": self.call.input, "tool_use_id": self.call_id}

    @property
    def names(self) -> tuple[str, ...]:
        return self.call.names

    def fits(self, hook: PluginHook) -> bool:
        return HookCondition(hook.condition).fits(self.call)

    @staticmethod
    def limit(own: float | None) -> int:
        return ToolHookEvent._capped(own, settings.TOOL_HOOK_MAX_SECONDS)


@dataclass(frozen=True)
class PreToolUse(ToolHookEvent):
    """A tool call, before the tool runs."""

    name = PRE_TOOL_USE

    def texts(self, results: Sequence[tuple[RunPlugin, HookResult]], outcome: HookOutcome) -> list[HookText]:
        return HookTexts.about_call(results, outcome)

    def result(self, answer: HookAnswer, hook: PluginHook) -> HookResult:
        return answer.tool_result(hook, self.call)


@dataclass(frozen=True)
class PostToolUse(ToolHookEvent):
    """A tool call that succeeded.

    Args:
        response: Its result, as its hooks get it.
    """

    response: Any = None

    name = POST_TOOL_USE

    def _fields(self) -> dict[str, Any]:
        return {**super()._fields(), "tool_response": self.response}

    def texts(self, results: Sequence[tuple[RunPlugin, HookResult]], outcome: HookOutcome) -> list[HookText]:
        return HookTexts.about_result(results)

    def result(self, answer: HookAnswer, hook: PluginHook) -> HookResult:
        return answer.feedback(hook, self.call, self.response)

    def failure(self, hook: PluginHook) -> HookResult:
        return HookResult(failed=hook.blocks_on_failure)
