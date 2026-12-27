"""The system prompt and tools a session's first model call sent, and the facts they state.

Claude ties each thinking block to the system prompt, the tools and the messages before it, and every provider's prompt
cache starts at the first byte, so a prompt rendered anew for each run costs a resumed session both.
``StablePromptMiddleware`` sends the kept prompt on every later call and tells the agent which facts changed since.
"""

from __future__ import annotations

import base64
import hashlib
import json
import zlib
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any, NamedTuple

from langchain_core.messages import SystemMessage
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool

from automation.agent.deferred.state import LOADED_TOOL_NAMES_KEY

if TYPE_CHECKING:
    from collections.abc import Container, Iterable, Mapping

    from langchain.agents.middleware import ModelRequest

SENT_PROMPT_KEY = "sent_prompt"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def canonical_json(schema: Any) -> str:
    """``schema`` as one text, whatever the order of its keys and of its ``required`` lists, which mean the same."""
    return json.dumps(_with_sorted_required(schema), sort_keys=True)


def _with_sorted_required(schema: Any) -> Any:
    if isinstance(schema, list):
        return [_with_sorted_required(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    return {
        key: sorted(value, key=str) if key == "required" and isinstance(value, list) else _with_sorted_required(value)
        for key, value in schema.items()
    }


def _lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


@dataclass(frozen=True, kw_only=True)
class Fact:
    """Something the system prompt or a tool description states that can change during a session.

    ``value`` is what is compared, and ``statement`` is what the agent reads once it no longer knows the value.
    """

    key: str
    value: str
    statement: str

    @property
    def digest(self) -> str:
        return _digest(self.value)

    @property
    def record(self) -> str:
        """What the sent prompt keeps of the fact, to compare a later run's with."""
        return self.digest

    def changed_from(self, record: str | None) -> bool:
        return record != self.record

    def announcement(self, record: str | None) -> str:
        """What the agent reads, given the ``record`` of what its system prompt says."""
        return self.statement


class LinesFact(Fact):
    """A text whose lines stand on their own, in any order: the agent reads only the lines added to and removed from
    what its system prompt says. ``statement`` names the text, in the singular."""

    @property
    def digest(self) -> str:
        return _digest("\n".join(sorted(set(_lines(self.value)))))

    @property
    def record(self) -> str:
        return self.value

    def changed_from(self, record: str | None) -> bool:
        return set(_lines(record or "")) != set(_lines(self.value))

    def announcement(self, record: str | None) -> str:
        before, now = _lines(record or ""), _lines(self.value)
        changes = {
            "Added": [line for line in now if line not in before],
            "Removed": [line for line in before if line not in now],
        }
        parts = ["\n".join([f"{label}:", *lines]) for label, lines in changes.items() if lines]
        if not parts:
            return f"{self.statement} is again as the system prompt or the tool's own description gives it."
        return "\n".join([f"{self.statement} is no longer what you were given at the start.", *parts])


class Mention(NamedTuple):
    """A skill, a skill warning, a plugin's subagent or a tool of a person's own MCP server, as the prompt, a tool's
    description or a reminder names it.

    ``line`` is a digest of the whole line, since two people's can share a name. ``owner`` is the person whose server
    the tool comes from, ``None`` for anything else.
    """

    line: str
    owner: int | None = None

    @classmethod
    def of(cls, line: str, *, owner: int | None = None) -> Mention:
        return cls(_digest(line), owner)

    def may_stay(self, lines: Container[str], person: int | None) -> bool:
        """Whether a run that acts for ``person`` and has ``lines`` may still be shown it: a run that lost one of its
        person's own tools is told so instead."""
        return self.line in lines or (self.owner is not None and self.owner == person)


class SentTool(NamedTuple):
    name: str
    description: str
    parameters: str

    @classmethod
    def of(cls, tool: BaseTool) -> SentTool:
        parameters = convert_to_openai_tool(tool)["function"].get("parameters")
        return cls(tool.name, tool.description, _digest(canonical_json(parameters)))

    @property
    def fact(self) -> Fact:
        return LinesFact(
            key=f"tool:{self.name}", value=self.description, statement=f"The description of the `{self.name}` tool"
        )


def session_tools(request: ModelRequest) -> list[SentTool]:
    """The tools every call of the session binds: not the deferred ones some models get appended once loaded."""
    loaded = request.state.get(LOADED_TOOL_NAMES_KEY) or ()
    return [SentTool.of(tool) for tool in request.tools if isinstance(tool, BaseTool) and tool.name not in loaded]


@dataclass(frozen=True)
class SentPrompt:
    system: tuple[dict[str, Any], ...]
    tools: tuple[SentTool, ...]
    facts: Mapping[str, str]
    model_guidance: str
    mentions: frozenset[Mention]

    @classmethod
    def of(
        cls, request: ModelRequest, facts: Iterable[Fact], *, model_guidance: str, mentions: frozenset[Mention]
    ) -> SentPrompt:
        blocks = request.system_message.content_blocks if request.system_message else []
        return cls(
            system=tuple({key: value for key, value in block.items() if key != "cache_control"} for block in blocks),
            tools=tuple(session_tools(request)),
            facts={fact.key: fact.record for fact in facts},
            model_guidance=model_guidance,
            mentions=mentions,
        )

    @classmethod
    def for_request(cls, request: ModelRequest, *, model_guidance: str) -> SentPrompt | None:
        """The thread's sent prompt, or ``None`` when it has none or it no longer fits: the prompt explains the tools
        and holds the guidance for the run's model, so it can't outlive either."""
        if (sent := cls.of_state(request.state)) is None:
            return None
        same_tools = sent._signature(sent.tools) == sent._signature(session_tools(request))
        return sent if same_tools and sent.model_guidance == model_guidance else None

    @classmethod
    def of_state(cls, state: Mapping[str, Any]) -> SentPrompt | None:
        """The prompt the thread keeps, whether or not it still fits."""
        return cls._load(dumped) if (dumped := state.get(SENT_PROMPT_KEY)) else None

    @classmethod
    @lru_cache(maxsize=32)
    def _load(cls, dumped: str) -> SentPrompt:
        """The prompt that :meth:`dump` gave, cached because every model call reads it more than once."""
        kept = json.loads(zlib.decompress(base64.b64decode(dumped)))
        return cls(
            system=tuple(kept["system"]),
            tools=tuple(SentTool(*tool) for tool in kept["tools"]),
            facts=kept["facts"],
            model_guidance=kept["model_guidance"],
            mentions=frozenset(Mention(*mention) for mention in kept["mentions"]),
        )

    @staticmethod
    def _signature(tools: Iterable[SentTool]) -> set[tuple[str, str]]:
        return {(tool.name, tool.parameters) for tool in tools}

    @property
    def records(self) -> dict[str, str]:
        """The record of every fact the prompt and the tool descriptions state."""
        return {**self.facts, **{tool.fact.key: tool.fact.record for tool in self.tools}}

    def dump(self) -> str:
        """The value of the ``sent_prompt`` channel. Every checkpoint holds it whole, hence the compression."""
        # The facts repeat parts of the prompt: next to it, they fall inside zlib's 32 KB window.
        kept = {
            "tools": self.tools,
            "system": self.system,
            "facts": self.facts,
            "model_guidance": self.model_guidance,
            "mentions": list(self.mentions),
        }
        return base64.b64encode(zlib.compress(json.dumps(kept).encode(), level=9)).decode()

    def replay(self, request: ModelRequest) -> ModelRequest:
        """``request`` with this prompt and these tools, keeping the cache breakpoints the request's own carry."""
        composed = request.system_message.content_blocks if request.system_message else []
        marks: dict[int, Any] = {
            i: block["cache_control"] for i, block in enumerate(composed) if "cache_control" in block
        }
        blocks: list[str | dict] = [
            {**block, "cache_control": marks[i]} if i in marks else dict(block) for i, block in enumerate(self.system)
        ]
        by_name = {tool.name: tool for tool in request.tools if isinstance(tool, BaseTool)}
        sent = [self._described(by_name[tool.name], tool.description) for tool in self.tools]
        names = {tool.name for tool in self.tools}
        others = [tool for tool in request.tools if not (isinstance(tool, BaseTool) and tool.name in names)]
        return request.override(
            system_message=SystemMessage(content=blocks) if blocks else None, tools=[*sent, *others]
        )

    @staticmethod
    def _described(tool: BaseTool, description: str) -> BaseTool:
        return tool if tool.description == description else tool.model_copy(update={"description": description})
