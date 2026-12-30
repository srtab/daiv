"""The messages repository memory must not read: marked here, those that hold a skill's text, and command replies;
marked in :mod:`automation.agent.hooks.replies`, those a hook kept from the agent, and DAIV's replies for hooks.

Unlike the synthetic mark, these hide nothing from people. ``memory`` reads them once the run is over, when the skills
the run had may be gone. They also decide where a long result is saved, and what the history that compaction saves
leaves out.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from langchain_core.messages import BaseMessage
from plugins.runs import PLUGINS_PATH
from skills.constants import SKILLS_PATH

from automation.agent.constants import SKILL_RESULTS_PATH, SKILLS_TOOL_NAME
from automation.agent.hooks.replies import hook_reply, is_kept_from_agent
from automation.agent.tool_media import ToolContent
from automation.agent.utils import extract_text_content

if TYPE_CHECKING:
    from collections.abc import Mapping

    from langgraph.types import Command
    from skills.bundle import SkillText

LEFT_OUT_KWARG = "daiv_not_for_memory"

_SKILL_PATHS = (SKILLS_PATH, PLUGINS_PATH, SKILL_RESULTS_PATH)


def leave_out_of_memory(result: BaseMessage | Command) -> None:
    """Mark ``result``, or each message a ``Command`` adds."""
    for message in result_messages(result):
        message.additional_kwargs[LEFT_OUT_KWARG] = True


def is_left_out_of_memory(message: Any) -> bool:
    marked = bool((getattr(message, "additional_kwargs", None) or {}).get(LEFT_OUT_KWARG))
    return marked or is_kept_from_agent(message) or hook_reply(message) is not None


def result_messages(result: BaseMessage | Command) -> list[BaseMessage]:
    """The messages a tool call's ``result`` adds to the conversation."""
    return [message for message in ToolContent.messages(result) if isinstance(message, BaseMessage)]


def names_skill(tool_call: Mapping[str, Any]) -> bool:
    """Whether ``tool_call`` runs a skill or names, in its arguments, a folder that holds skill text."""
    return tool_call.get("name") == SKILLS_TOOL_NAME or _names_skill_path(str(tool_call.get("args", {})))


def _names_skill_path(text: str) -> bool:
    return any(path in text for path in _SKILL_PATHS)


class SkillMarks:
    """Marks the tool results that hold a skill: those of :func:`names_skill` calls, and those that name a folder of
    skill text or hold ``skill_text``, the text of the files placed in ``/workspace/skills``."""

    def __init__(self, skill_text: SkillText) -> None:
        self._skill_text = skill_text

    async def amark(self, tool_call: Mapping[str, Any], result: BaseMessage | Command) -> None:
        if names_skill(tool_call) or await self._holds_skill(result):
            leave_out_of_memory(result)

    async def _holds_skill(self, result: BaseMessage | Command) -> bool:
        text = "\n".join(extract_text_content(message.content) for message in result_messages(result))
        return _names_skill_path(text) or await asyncio.to_thread(self._skill_text.appears_in, text)
