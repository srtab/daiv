"""Reads what a plugin's agent asks for, in Claude Code's subagent format:
https://code.claude.com/docs/en/sub-agents.

DAIV keeps the names as the plugin writes them; a run maps them to its own models and tools
(``automation.agent.plugin_agents``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping  # noqa: TC003
from dataclasses import dataclass
from typing import Any, Self

from plugins.reasons import Code, PartSkippedError


@dataclass(frozen=True)
class PluginAgent:
    """The model and the tools one of a plugin's agents asks for.

    Args:
        model: The model it names; empty when it names none.
        tools: The tools it may use; ``None`` when it names none, so it gets them all.
        disallowed_tools: The tools it may not use, whatever ``tools`` says.
    """

    model: str = ""
    tools: tuple[str, ...] | None = None
    disallowed_tools: tuple[str, ...] = ()

    # A comma inside the parentheses of ``Bash(git add, git commit)`` is part of the entry.
    _ENTRY = re.compile(r"[^,(]+(?:\([^)]*\)?[^,(]*)*")
    MAX_MODEL_LENGTH = 200
    MAX_TOOLS_LENGTH = 16 * 1024

    @classmethod
    def read(cls, frontmatter: Mapping[str, Any]) -> Self:
        """What the ``frontmatter`` of an agent's file asks for.

        Raises :class:`PartSkippedError` when a list of tools isn't one.
        """
        model = frontmatter.get("model")
        return cls(
            model=model.strip()[: cls.MAX_MODEL_LENGTH] if isinstance(model, str) and model.isprintable() else "",
            tools=cls._tools(frontmatter, "tools"),
            disallowed_tools=cls._tools(frontmatter, "disallowedTools") or (),
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        tools = data["tools"]
        return cls(data["model"], None if tools is None else tuple(tools), tuple(data["disallowed_tools"]))

    @classmethod
    def _tools(cls, frontmatter: Mapping[str, Any], field: str) -> tuple[str, ...] | None:
        """The names in ``field``, a list or a text with commas between them; ``None`` without the field."""
        value = frontmatter.get(field)
        if value is None:
            return None
        lines = [value] if isinstance(value, str) else value
        if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
            raise PartSkippedError(Code.FIELD_STRINGS, field=field)
        if sum(map(len, lines)) > cls.MAX_TOOLS_LENGTH:
            raise PartSkippedError(Code.FIELD_LENGTH, field=field, max=cls.MAX_TOOLS_LENGTH)
        names = [name for line in lines for entry in cls._ENTRY.findall(line) if (name := entry.strip())]
        if not all(name.isprintable() for name in names):
            raise PartSkippedError(Code.FIELD_VALUE, field=field)
        return tuple(dict.fromkeys(names))
