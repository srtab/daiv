"""The tool definitions ``tool_search`` results put in the conversation.

Each result keeps in its artifact the definition of every tool it loaded, as it was then. A later run declares the tool
from there, so the history keeps its bytes although the live tool changed, and can tell the agent that it did. The
messages hold the definitions, not a state channel, which every checkpoint would repeat whole: the session archive keeps
them, ``/clear`` drops them, and compaction only hides them from the model.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any, NamedTuple

from langchain_core.messages import ToolMessage

from automation.agent.sent_prompt import Fact

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from langchain_core.messages import AnyMessage

    from automation.agent.deferred.index import DeferredToolsIndex, ToolEntry

LOADED_TOOLS_ARTIFACT_KEY = "loaded_tools"


@dataclass(frozen=True)
class ToolDefinition:
    """A tool's definition in OpenAI's format, as the JSON text ``tool_search`` shows the model."""

    text: str

    @classmethod
    def of(cls, schema: Mapping[str, Any]) -> ToolDefinition:
        return cls(json.dumps(schema, separators=(",", ":")))

    @cached_property
    def function(self) -> dict[str, Any]:
        return json.loads(self.text)["function"]

    @cached_property
    def canonical(self) -> str:
        """The definition as one text, whatever the order of its keys."""
        return json.dumps(self.function, sort_keys=True)

    def same_as(self, other: ToolDefinition) -> bool:
        """Whether both define the same tool: a server that only reorders a schema's keys has not changed it."""
        return self == other or self.canonical == other.canonical


class LoadResult(NamedTuple):
    """A ``tool_search`` result that loaded tools.

    A tool's definition is ``None`` when it has no JSON schema, or when the result predates stored definitions.
    """

    position: int
    definitions: dict[str, ToolDefinition | None]

    @staticmethod
    def artifact(entries: Iterable[ToolEntry]) -> dict[str, dict[str, str | None]]:
        return {
            LOADED_TOOLS_ARTIFACT_KEY: {
                entry.name: entry.definition.text if entry.definition else None for entry in entries
            }
        }

    @classmethod
    def all_in(cls, messages: Iterable[AnyMessage]) -> list[LoadResult]:
        return [
            cls(position, definitions)
            for position, message in enumerate(messages)
            if (definitions := cls._definitions(message))
        ]

    @staticmethod
    def latest(results: Iterable[LoadResult]) -> dict[str, ToolDefinition | None]:
        """Each tool's definition in the last of ``results`` that loaded it."""
        return {name: definition for result in results for name, definition in result.definitions.items()}

    @staticmethod
    def _definitions(message: AnyMessage) -> dict[str, ToolDefinition | None]:
        if not isinstance(message, ToolMessage) or message.status == "error" or not isinstance(message.artifact, dict):
            return {}
        loaded = message.artifact.get(LOADED_TOOLS_ARTIFACT_KEY) or {}
        texts = loaded if isinstance(loaded, dict) else dict.fromkeys(loaded)
        return {name: ToolDefinition(text) if text else None for name, text in texts.items()}


class LoadedToolFact(Fact):
    """What changed in a loaded tool. The agent read the tool in a ``tool_search`` result, never in the system prompt,
    so it is news whatever the sent prompt recorded."""

    def changed_from(self, record: str | None) -> bool:
        return True


class ChangedTool(NamedTuple):
    """A loaded tool whose live definition is no longer the one the agent last loaded."""

    name: str
    parameters_changed: bool
    live: ToolDefinition

    @classmethod
    def all_in(cls, messages: Iterable[AnyMessage], index: DeferredToolsIndex) -> list[ChangedTool]:
        """The tools ``messages`` loaded whose definition in ``index`` is another one."""
        return [
            cls(name, read.function.get("parameters") != now.function.get("parameters"), now)
            for name, read in LoadResult.latest(LoadResult.all_in(messages)).items()
            if read is not None
            and (entry := index.get(name)) is not None
            and (now := entry.definition) is not None
            and not read.same_as(now)
        ]

    @property
    def fact(self) -> Fact:
        if self.parameters_changed:
            statement = (
                f"The parameters of the `{self.name}` tool changed after you loaded it, and a call with the old ones "
                "is refused. Load it again with `tool_search` before you call it."
            )
        else:
            statement = (
                f"The description of the `{self.name}` tool changed after you loaded it. Load it again with "
                "`tool_search` to read the new one."
            )
        return LoadedToolFact(key=f"loaded_tool:{self.name}", value=self.live.canonical, statement=statement)
