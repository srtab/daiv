from __future__ import annotations

import json
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar

from plugins.conf import settings
from plugins.hooks import SESSION_START, USER_PROMPT_SUBMIT

from automation.agent.constants import REPO_PATH
from automation.agent.hooks.answers import HookResult
from automation.agent.hooks.replies import Stop

if TYPE_CHECKING:
    from plugins.hooks import PluginHook

    from automation.agent.hooks.answers import HookAnswer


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
        source: Why it happened: a hook's matcher is compared with it, and its text is stored with it.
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
    def _fields(self) -> dict[str, str]:
        """The fields only this event has."""

    @staticmethod
    @abstractmethod
    def limit(own: float | None) -> int:
        """How many seconds a hook may take whose own timeout is ``own``."""

    @staticmethod
    @abstractmethod
    def result(answer: HookAnswer, hook: PluginHook) -> HookResult:
        """What the ``answer`` of ``hook`` comes to.

        Raises :class:`~automation.agent.hooks.answers.HookFailedError` when the hook failed.
        """

    @staticmethod
    def failure(hook: PluginHook) -> HookResult:
        """What it comes to that ``hook`` failed."""
        return HookResult()


@dataclass(frozen=True)
class SessionStart(HookEvent):
    """The start of a session, or of what follows a ``/clear`` or a compaction.

    Args:
        source: Which of these it is.
    """

    source: SessionSource

    name = SESSION_START

    def _fields(self) -> dict[str, str]:
        return {"source": self.source.value}

    @staticmethod
    def limit(own: float | None) -> int:
        limit = min(own or settings.SESSION_START_HOOK_TIMEOUT_SECONDS, settings.SESSION_START_HOOK_MAX_SECONDS)
        return math.ceil(limit)

    @staticmethod
    def result(answer: HookAnswer, hook: PluginHook) -> HookResult:
        return HookResult(text=answer.session_text(hook))


@dataclass(frozen=True)
class UserPromptSubmit(HookEvent):
    """A message that a run brings, before the agent reads it.

    Args:
        prompt: The message's text.
    """

    source: str = field(default="", init=False)
    prompt: str

    name = USER_PROMPT_SUBMIT

    def _fields(self) -> dict[str, str]:
        return {"prompt": self.prompt}

    @staticmethod
    def limit(own: float | None) -> int:
        return math.ceil(min(own or settings.PROMPT_HOOK_MAX_SECONDS, settings.PROMPT_HOOK_MAX_SECONDS))

    @staticmethod
    def result(answer: HookAnswer, hook: PluginHook) -> HookResult:
        return answer.prompt_result(hook)

    @staticmethod
    def failure(hook: PluginHook) -> HookResult:
        return HookResult(stop=Stop.FAILED) if hook.blocks_on_failure else HookResult()
