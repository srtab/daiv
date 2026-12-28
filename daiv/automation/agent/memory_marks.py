"""The mark on messages repository memory must not read: those that hold a skill's text, and command replies.

Unlike the synthetic mark, it hides nothing from people. ``memory`` reads it once the run is over, when the skills the
run had may be gone.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain_core.messages import BaseMessage
from skills.constants import SKILLS_PATH

from automation.agent.constants import SKILLS_TOOL_NAME
from automation.agent.tool_media import ToolContent

if TYPE_CHECKING:
    from collections.abc import Mapping

    from langgraph.types import Command

LEFT_OUT_KWARG = "daiv_not_for_memory"


def leave_out_of_memory(result: BaseMessage | Command) -> None:
    """Mark ``result``, or each message a ``Command`` adds."""
    for message in result_messages(result):
        message.additional_kwargs[LEFT_OUT_KWARG] = True


def is_left_out_of_memory(message: Any) -> bool:
    return bool((getattr(message, "additional_kwargs", None) or {}).get(LEFT_OUT_KWARG))


def result_messages(result: BaseMessage | Command) -> list[BaseMessage]:
    """The messages a tool call's ``result`` adds to the conversation."""
    return [message for message in ToolContent.messages(result) if isinstance(message, BaseMessage)]


def names_skill(tool_call: Mapping[str, Any]) -> bool:
    """Whether ``tool_call`` runs a skill or names the skills folder in its arguments."""
    return tool_call.get("name") == SKILLS_TOOL_NAME or SKILLS_PATH in str(tool_call.get("args", {}))
