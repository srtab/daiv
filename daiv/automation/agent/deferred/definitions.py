"""The tool definitions ``tool_search`` results put in the conversation.

Each result keeps in its artifact the definition of every tool it loaded, as it was then. A later run declares the tool
from there, so the history keeps its bytes although the live tool changed, and can tell the agent that it did. The
messages hold the definitions, not a state channel, which every checkpoint would repeat whole: the session archive keeps
them, ``/clear`` drops them, and compaction only hides them from the model. The result also names the person behind a
tool from an MCP server of their own, so that a run for somebody else does not declare it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cached_property, lru_cache
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple

from langchain_core.messages import ToolMessage

from automation.agent.sent_prompt import Fact, canonical_json

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from langchain_core.messages import AnyMessage

    from automation.agent.deferred.index import DeferredToolsIndex, ToolEntry

LOADED_TOOLS_ARTIFACT_KEY = "loaded_tools"
TOOL_OWNERS_ARTIFACT_KEY = "tool_owners"


@dataclass(frozen=True)
class ToolDefinition:
    """A tool's definition in OpenAI's format, as the JSON text ``tool_search`` shows the model."""

    text: str

    @classmethod
    def of(cls, schema: Mapping[str, Any]) -> ToolDefinition:
        return cls(json.dumps(schema, separators=(",", ":")))

    @classmethod
    @lru_cache(maxsize=256)
    def stored(cls, text: str) -> ToolDefinition:
        """The definition a result keeps, cached because every model call reads the whole history's again."""
        return cls(text)

    @cached_property
    def function(self) -> dict[str, Any]:
        return json.loads(self.text)["function"]

    @cached_property
    def canonical(self) -> str:
        """The definition as one text, whatever the order of its keys and required parameters."""
        return canonical_json(self.function)

    @cached_property
    def parameters(self) -> str:
        return canonical_json(self.function.get("parameters"))

    def same_as(self, other: ToolDefinition) -> bool:
        """Whether both define the same tool: a server that only reorders a schema has not changed it."""
        return self == other or self.canonical == other.canonical


class LoadResult(NamedTuple):
    """A ``tool_search`` result that loaded tools.

    A tool's definition is ``None`` when it has no JSON schema, or when the result predates stored definitions.
    ``owners`` holds the person behind each tool that comes from an MCP server of their own.
    """

    position: int
    definitions: dict[str, ToolDefinition | None]
    owners: Mapping[str, int | None] = MappingProxyType({})

    @staticmethod
    def artifact(entries: Sequence[ToolEntry], *, person: int | None = None) -> dict[str, dict[str, Any]]:
        """What the result of a run that acts for ``person`` keeps of ``entries``."""
        return {
            LOADED_TOOLS_ARTIFACT_KEY: {
                entry.name: entry.definition.text if entry.definition else None for entry in entries
            },
            TOOL_OWNERS_ARTIFACT_KEY: {entry.name: person for entry in entries if entry.personal},
        }

    @classmethod
    def all_in(cls, messages: Iterable[AnyMessage]) -> list[LoadResult]:
        results = (cls._of(position, message) for position, message in enumerate(messages))
        return [result for result in results if result is not None]

    @staticmethod
    def latest(results: Iterable[LoadResult]) -> dict[str, ToolDefinition | None]:
        """Each tool's definition in the last of ``results`` that loaded it."""
        return {name: definition for result in results for name, definition in result.definitions.items()}

    @classmethod
    def _of(cls, position: int, message: AnyMessage) -> LoadResult | None:
        if not isinstance(message, ToolMessage) or message.status == "error" or not isinstance(message.artifact, dict):
            return None
        if not (loaded := message.artifact.get(LOADED_TOOLS_ARTIFACT_KEY)):
            return None
        texts = loaded if isinstance(loaded, dict) else dict.fromkeys(loaded)
        definitions = {name: ToolDefinition.stored(text) if text else None for name, text in texts.items()}
        return cls(position, definitions, message.artifact.get(TOOL_OWNERS_ARTIFACT_KEY) or {})

    def shown_to(self, person: int | None) -> LoadResult:
        """This result for a run that acts for ``person``, without the definition of any other person's own tool."""
        return self._replace(
            definitions={
                name: definition if self.owners.get(name, person) == person else None
                for name, definition in self.definitions.items()
            }
        )


@dataclass(frozen=True, kw_only=True)
class LoadedToolFact(Fact):
    """How a loaded tool compares with what the agent read. It read the tool in a ``tool_search`` result, never in the
    system prompt, so a change is news whatever the sent prompt recorded, and no change is news only after a reminder
    said there was one."""

    changed: bool

    def changed_from(self, record: str | None) -> bool:
        return self.changed


class LoadedTool(NamedTuple):
    """A tool as the agent last loaded it, and as it is now."""

    name: str
    read: ToolDefinition
    live: ToolDefinition

    @classmethod
    def all_in(cls, messages: Iterable[AnyMessage], index: DeferredToolsIndex) -> list[LoadedTool]:
        """The tools ``messages`` loaded that ``index`` still has, where both definitions are known."""
        return [
            cls(name, read, now)
            for name, read in LoadResult.latest(LoadResult.all_in(messages)).items()
            if read is not None and (entry := index.get(name)) is not None and (now := entry.definition) is not None
        ]

    @property
    def changed(self) -> bool:
        return not self.read.same_as(self.live)

    @property
    def parameters_changed(self) -> bool:
        return self.read.parameters != self.live.parameters

    @property
    def fact(self) -> Fact:
        if self.parameters_changed:
            statement = (
                f"The parameters of the `{self.name}` tool changed after you loaded it, and a call with the old ones "
                "is refused. Load it again with `tool_search` before you call it."
            )
        elif self.changed:
            statement = (
                f"The description of the `{self.name}` tool changed after you loaded it. Load it again with "
                "`tool_search` to read the new one."
            )
        else:
            statement = (
                f"The `{self.name}` tool is again as it was when you last loaded it. You can call it without loading "
                "it again."
            )
        return LoadedToolFact(
            key=f"loaded_tool:{self.name}", value=self.live.canonical, statement=statement, changed=self.changed
        )
