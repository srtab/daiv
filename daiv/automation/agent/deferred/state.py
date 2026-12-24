from __future__ import annotations

from typing import Annotated, NotRequired

from langchain.agents import AgentState
from langchain.agents.middleware.types import PrivateStateAttr

LOADED_TOOL_NAMES_KEY = "loaded_tool_names"


def union_loaded_tool_names(left: set[str] | None, right: set[str] | None) -> set[str]:
    """``left`` with ``right`` added, or nothing when ``right`` is ``None``, which ``/clear`` writes."""
    return (left or set()) | right if right is not None else set()


class DeferredToolsState(AgentState):
    loaded_tool_names: NotRequired[Annotated[set[str], PrivateStateAttr, union_loaded_tool_names]]
