"""DAIV's tools as the hooks of Claude Code plugins know them: their names, their arguments, and what becomes of a new
input that a hook gives a call."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Any

from plugins.manifest import SafeText
from pydantic import ValidationError

from automation.agent.constants import SKILLS_TOOL_NAME
from automation.agent.hooks.conditions import BashPattern
from automation.agent.middlewares.tool_args import MAX_INTEGER, MIN_INTEGER
from automation.agent.questions import ASK_USER_QUESTION_TOOL_NAME

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from langchain_core.tools import BaseTool

NAMES_MAX_CHARACTERS = 200


def _number(value: Any) -> int | None:
    """The whole number that a tool reads ``value`` as; ``None`` when it is none."""
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _of_number(convert: Callable[[int], int]) -> Callable[[Any], Any]:
    """``convert`` for a whole number; any other value stays as it is."""

    def converted(value: Any) -> Any:
        return value if (number := _number(value)) is None else convert(number)

    return converted


def _seconds(milliseconds: Any) -> Any:
    if isinstance(milliseconds, float) and math.isfinite(milliseconds):
        return math.ceil(milliseconds / 1000)
    return _of_number(lambda value: -(-value // 1000))(milliseconds)


def _questions(questions: Any) -> Any:
    if not isinstance(questions, list):
        return questions
    return [
        {"multiSelect" if name == "multi_select" else name: value for name, value in question.items()}
        if isinstance(question, dict)
        else question
        for question in questions
    ]


@dataclass(frozen=True)
class Argument:
    """How Claude Code's tool has one argument of DAIV's.

    Args:
        name: Its name there.
        there: Its value there, from DAIV's.
        back: DAIV's value, from the one there.
    """

    name: str
    there: Callable[[Any], Any] = lambda value: value
    back: Callable[[Any], Any] = lambda value: value


@dataclass(frozen=True)
class ClaudeTool:
    """The Claude Code tool that one of DAIV's tools is to a hook.

    Args:
        name: Its name.
        aliases: Other names that find it.
        arguments: DAIV's arguments that differ there, by DAIV's name.
        rewritable: Whether a hook may change its input. Only for a tool that acts in the sandbox.
        ignored: Arguments of the Claude Code tool that change nothing in DAIV.
    """

    name: str
    aliases: tuple[str, ...] = ()
    arguments: Mapping[str, Argument] = field(default_factory=dict)
    rewritable: bool = False
    ignored: frozenset[str] = frozenset()

    def input(self, args: Mapping[str, Any]) -> dict[str, Any]:
        """Its input for a call that DAIV's tool gets ``args`` of."""
        there = {}
        for name, value in args.items():
            argument = self.arguments.get(name) or Argument(name)
            there[argument.name] = argument.there(value)
        return there


class ClaudeAgentTool(ClaudeTool):
    """``Agent``, whose ``prompt`` is DAIV's whole ``description`` and whose ``description`` is the first line of it."""

    def input(self, args: Mapping[str, Any]) -> dict[str, Any]:
        task = args.get("description")
        if not isinstance(task, str):
            return dict(args)
        title = next(iter(task.strip().splitlines()), "")
        return {**args, "description": title, "prompt": task}


CLAUDE_TOOLS: Mapping[str, ClaudeTool] = {
    "bash": ClaudeTool(
        "Bash",
        arguments={"timeout": Argument("timeout", _of_number(lambda seconds: seconds * 1000), _seconds)},
        rewritable=True,
        ignored=frozenset({"description"}),
    ),
    "read_file": ClaudeTool(
        "Read",
        arguments={
            "offset": Argument("offset", _of_number(lambda line: line + 1), _of_number(lambda line: max(line - 1, 0)))
        },
        rewritable=True,
    ),
    "ls": ClaudeTool("LS", rewritable=True),
    "write_file": ClaudeTool("Write", rewritable=True),
    "edit_file": ClaudeTool("Edit", rewritable=True),
    "glob": ClaudeTool("Glob", rewritable=True),
    "grep": ClaudeTool("Grep", arguments={"ignore_case": Argument("-i")}, rewritable=True),
    "web_search": ClaudeTool("WebSearch"),
    "web_fetch": ClaudeTool("WebFetch"),
    "write_todos": ClaudeTool("TodoWrite"),
    SKILLS_TOOL_NAME: ClaudeTool("Skill", arguments={"skill_args": Argument("args")}),
    "task": ClaudeAgentTool("Agent", aliases=("Task",)),
    ASK_USER_QUESTION_TOOL_NAME: ClaudeTool(
        "AskUserQuestion", arguments={"questions": Argument("questions", _questions)}
    ),
}


@dataclass(frozen=True)
class Rewrite:
    """What becomes of a new input that a hook gave a call.

    Args:
        args: The arguments to run the call with; ``None`` when DAIV doesn't use the input, so the call can't run.
        why: Why not, without anything the hook wrote, since every member of the session may read it.
        detail: What only a run with the hook's plugin may read.
    """

    args: Mapping[str, Any] | None = None
    why: str = ""
    detail: str = ""


class UnusableInputError(Exception):
    """DAIV doesn't run a call with the input a hook gave it: ``why`` and ``detail`` as in :class:`Rewrite`."""

    def __init__(self, why: str, detail: str = "") -> None:
        super().__init__(why)
        self.why = why
        self.detail = detail


@dataclass(frozen=True)
class ToolCall:
    """A tool call that the agent wants to make, with its arguments decoded.

    Args:
        tool: The tool.
        name: DAIV's name of it.
        args: The arguments it would run with.
    """

    tool: BaseTool
    name: str
    args: Mapping[str, Any]

    @cached_property
    def claude(self) -> ClaudeTool:
        return CLAUDE_TOOLS.get(self.name) or ClaudeTool(self.name)

    @property
    def names(self) -> tuple[str, ...]:
        """The names by which a hook finds it, Claude Code's own first."""
        return (self.claude.name, *self.claude.aliases)

    @cached_property
    def input(self) -> dict[str, Any]:
        """Its input, in Claude Code's fields."""
        return self.claude.input(self.args)

    @cached_property
    def commands(self) -> frozenset[str] | None:
        """The commands a ``bash`` call runs, parsed once for all hooks; ``None`` when DAIV can't tell."""
        command = self.args.get("command")
        return BashPattern.commands_in(command) if isinstance(command, str) else None

    def rewrite(self, new_input: Mapping[str, Any]) -> Rewrite | None:
        """What the ``new_input`` a hook gave makes of the call; ``None`` when it says the same as the call's own."""
        try:
            args = self._new_args(new_input)
        except UnusableInputError as error:
            return Rewrite(why=error.why, detail=error.detail)
        return None if args is None else Rewrite(args)

    def _new_args(self, new_input: Mapping[str, Any]) -> dict[str, Any] | None:
        try:
            if self._canonical(new_input) == self._canonical(self.input):
                return None
            if not self.claude.rewritable:
                raise UnusableInputError(
                    f"The hook changed the call's input, which DAIV allows only for `bash` and the file tools, not for "
                    f"`{self.name}`."
                )
            args = self._back(new_input)
            new = self._validated(args)
            return None if new == self._own_validated else args
        except RecursionError:
            raise UnusableInputError("The hook changed the call's input to one that DAIV can't read.") from None

    def _back(self, new_input: Mapping[str, Any]) -> dict[str, Any]:
        """``new_input`` in DAIV's arguments. What the hook left as it was keeps the call's own value."""
        names = {argument.name: (name, argument.back) for name, argument in self.claude.arguments.items()}
        fields = self._schema.model_fields
        args, unknown = {}, []
        for there, value in new_input.items():
            name, back = names.get(there, (there, lambda value: value))
            is_own = there in self.input and self._canonical(value) == self._canonical(self.input[there])
            if name not in fields or (there not in names and there in self.claude.arguments):
                if not (is_own or value is None or value is False or there in self.claude.ignored):
                    unknown.append(there)
            elif is_own:
                args[name] = self.args[name]
            elif value is not None:
                if isinstance(value, float) and value.is_integer():
                    value = int(value)
                args[name] = back(value)
        if unknown:
            shown = SafeText.safe(", ".join(sorted(unknown)))
            if len(shown) > NAMES_MAX_CHARACTERS:
                shown = f"{shown[:NAMES_MAX_CHARACTERS]}…"
            raise UnusableInputError(
                f"The hook changed the call's input to one with an argument that `{self.name}` doesn't take.",
                f"`{self.name}` doesn't take: {shown}",
            )
        return args

    def _validated(self, args: Mapping[str, Any]) -> dict[str, Any]:
        """``args`` as the tool reads them, with its defaults."""
        for name, field_info in self._schema.model_fields.items():
            if field_info.is_required() and name not in args:
                raise UnusableInputError(
                    f"The hook changed the call's input to one without `{name}`, which `{self.name}` needs."
                )
        for name, value in args.items():
            if not self._can_store(value):
                raise self._wrong_value(name)
        try:
            read = self._schema.model_validate(dict(args)).model_dump()
        except ValidationError as error:
            raise self._wrong_value(str(error.errors()[0]["loc"][0])) from None
        for name, value in args.items():
            if value != self.args.get(name) and type(read[name]) is not type(value):
                raise self._wrong_value(name)
        return read

    def _wrong_value(self, name: str) -> UnusableInputError:
        return UnusableInputError(
            f"The hook changed the call's input to one whose `{name}` isn't a value that `{self.name}` takes."
        )

    @property
    def _own_validated(self) -> dict[str, Any] | None:
        try:
            return self._schema.model_validate(dict(self.args)).model_dump()
        except ValidationError:
            return None

    @property
    def _schema(self) -> Any:
        return self.tool.tool_call_schema

    @staticmethod
    def _can_store(value: Any) -> bool:
        if isinstance(value, str):
            try:
                value.encode()
            except UnicodeEncodeError:
                return False
        return not isinstance(value, int) or MIN_INTEGER <= value <= MAX_INTEGER

    @classmethod
    def _canonical(cls, value: Any) -> str:
        """``value`` as text that is the same for every way to write it in JSON: whatever the order of the keys, and
        with a null or a whole number's fraction left out."""
        return json.dumps(cls._plain(value), sort_keys=True)

    @classmethod
    def _plain(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {key: cls._plain(item) for key, item in value.items() if item is not None}
        if isinstance(value, list):
            return [cls._plain(item) for item in value]
        return int(value) if isinstance(value, float) and value.is_integer() else value
