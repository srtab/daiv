"""Reads the hooks a plugin declares, in Claude Code's format: https://code.claude.com/docs/en/hooks.

A hook is a command a run starts in its sandbox when one of the run's events happens
(``automation.agent.hooks``).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping  # noqa: TC003
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NamedTuple, Self

import regex

from plugins.conf import settings
from plugins.reasons import Code, PartSkippedError, PluginRefusedError
from plugins.user_config import VARIABLE

if TYPE_CHECKING:
    from collections.abc import Callable

SESSION_START = "SessionStart"
USER_PROMPT_SUBMIT = "UserPromptSubmit"
PRE_TOOL_USE = "PreToolUse"
POST_TOOL_USE = "PostToolUse"
TOOL_EVENTS = frozenset({PRE_TOOL_USE, POST_TOOL_USE})
SUPPORTED_EVENTS = TOOL_EVENTS | {SESSION_START, USER_PROMPT_SUBMIT}


class HookChange(StrEnum):
    """Why the hooks that runs start may do something their plugin's owner has not seen."""

    DECLARED = "declared"  # An update adds or changes hooks.
    FILES = "files"  # An update changes the plugin's files, which its hooks may start, and no hook.
    RELEASE = "release"  # A DAIV release runs hooks that an earlier one skipped.


class HookMatcher:
    """Which names of an event a hook runs for, such as the sources of ``SessionStart``, in Claude Code's three forms:
    empty or ``*`` for all, a list of names, or a pattern found anywhere in the name.

    The pattern comes from the plugin, so it is checked before it is compiled and has a time limit when it is matched.
    """

    MAX_LENGTH = 1000
    TIMEOUT_SECONDS = 0.1
    _NAMES = re.compile(r"[A-Za-z0-9_\-, |]*")
    # Compiling copies what a counted repeat or a ``+`` repeats. Nested ones take gigabytes, which no time limit covers.
    MAX_REPEATED_GROUPS = 4
    _COUNTED_REPEAT = re.compile(r"\{[^{}]*\d[^{}]*\}")
    _VERBOSE = re.compile(r"\(\?[A-Za-z0-9]*x")
    _COMPILE_ERRORS = (
        regex.error,
        ArithmeticError,
        AttributeError,
        LookupError,
        MemoryError,
        RecursionError,
        TypeError,
        ValueError,
    )

    def __init__(self, matcher: str) -> None:
        self._matcher = matcher.strip()

    def check(self) -> None:
        """Raises :class:`PartSkippedError` for a pattern DAIV doesn't run."""
        if len(self._matcher) > self.MAX_LENGTH or self._is_costly:
            raise PartSkippedError(Code.HOOK_MATCHER_COST)
        if not self._is_list:
            try:
                self._compile()
            except self._COMPILE_ERRORS:
                raise PartSkippedError(Code.HOOK_MATCHER) from None

    def matches(self, name: str) -> bool:
        """Whether the hook runs for ``name``. A pattern that takes too long counts as a match, so that a hook which
        guards something is never left out."""
        if self._matcher in ("", "*"):
            return True
        if self._is_list:
            return name in {part.strip() for part in re.split(r"[|,]", self._matcher)}
        try:
            return self._compile().search(name, timeout=self.TIMEOUT_SECONDS, concurrent=True) is not None
        except (TimeoutError, *self._COMPILE_ERRORS):
            return True

    def _compile(self) -> Any:
        # The library's own cache would keep every plugin's compiled patterns in the worker's memory.
        return regex.compile(self._matcher, cache_pattern=False)

    @property
    def _is_costly(self) -> bool:
        # Verbose mode allows spaces and comments between a group and its ``+``, and inside a counted repeat.
        if self._VERBOSE.search(self._matcher):
            return "{" in self._matcher or self._matcher.count("+") > self.MAX_REPEATED_GROUPS
        repeated_groups = self._matcher.count(")+")
        return repeated_groups > self.MAX_REPEATED_GROUPS or self._COUNTED_REPEAT.search(self._matcher) is not None

    @property
    def _is_list(self) -> bool:
        return self._matcher == "*" or self._NAMES.fullmatch(self._matcher) is not None


class DeclaredHook(NamedTuple):
    """One handler of a hooks file, whose fields have the types Claude Code asks for."""

    event: str
    matcher: str
    handler: Mapping[str, Any]


@dataclass(frozen=True)
class PluginHook:
    """A command a plugin runs on an event.

    Args:
        event: The event, as Claude Code names it.
        command: The shell command, or the program to start when ``args`` is set.
        matcher: Which of the event's names it runs for (:class:`HookMatcher`); empty for ``UserPromptSubmit``.
        condition: Its ``if``, a permission rule that narrows the matcher; only a hook around tool calls has one.
        args: The program's arguments; ``None`` when a shell runs ``command``.
        timeout: How many seconds it may take; ``None`` for DAIV's own limit.
        on_failure: ``block`` when its failure stops what started it.
    """

    event: str
    command: str
    matcher: str = ""
    condition: str = ""
    args: tuple[str, ...] | None = None
    timeout: float | None = None
    on_failure: str = ""

    @classmethod
    def read(cls, declared: DeclaredHook, options: Mapping[str, Mapping[str, Any]], safe: Callable[[str], str]) -> Self:
        """The hook of a handler, for a plugin that declares ``options``; ``safe`` leaves out what can't be stored.

        Raises :class:`PartSkippedError` when DAIV doesn't run it.
        """
        event, matcher, handler = declared
        if event not in SUPPORTED_EVENTS:
            raise PartSkippedError(Code.HOOK_EVENT, event=safe(event)[:200])
        if handler["type"] != "command":
            raise PartSkippedError(Code.HOOK_TYPE)
        if handler.get("async") or handler.get("asyncRewake"):
            raise PartSkippedError(Code.HOOK_ASYNC)
        if handler.get("shell") not in (None, "bash"):
            raise PartSkippedError(Code.HOOK_SHELL)
        condition = handler.get("if") or ""
        if condition and event not in TOOL_EVENTS:
            raise PartSkippedError(Code.HOOK_CONDITION, event=event)
        if event == USER_PROMPT_SUBMIT:
            # Claude Code runs these hooks whatever their matcher says, an invalid one included.
            matcher = ""
        args = handler.get("args")
        hook = cls(
            event=event,
            command=safe(handler["command"]),
            matcher=safe(matcher).strip(),
            condition=safe(condition).strip(),
            args=None if args is None else tuple(safe(arg) for arg in args),
            timeout=handler.get("timeout"),
            on_failure=safe(handler.get("onFailure") or ""),
        )
        HookMatcher(hook.matcher).check()
        hook._check_options(options)
        return hook

    def _check_options(self, options: Mapping[str, Mapping[str, Any]]) -> None:
        if self.args is None:
            if "${user_config." in self.command:
                raise PartSkippedError(Code.HOOK_SHELL_OPTION)
            return
        for text in (self.command, *self.args):
            for _root, key in VARIABLE.findall(text):
                if options.get(key, {}).get("sensitive"):
                    raise PartSkippedError(Code.HOOK_SENSITIVE_OPTION, option=key)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        args = data["args"]
        values: dict[str, Any] = {**data, "args": None if args is None else tuple(args)}
        return cls(**values)

    @property
    def blocks_on_failure(self) -> bool:
        return self.on_failure == "block"

    @property
    def shown_command(self) -> str:
        """Its command with its arguments, for a page or a notice."""
        return " ".join((self.command, *(self.args or ())))


class HooksFile:
    """Reads the events of a hooks file, an inline object or a frontmatter's ``hooks``, and checks their shape.

    One field of the wrong type makes the whole file invalid, as in Claude Code.
    """

    STRINGS = ("command", "if", "shell", "onFailure")
    BOOLEANS = ("async", "asyncRewake")

    @classmethod
    def declared(cls, data: Mapping[str, Any]) -> list[DeclaredHook]:
        """The handlers of a hooks file, in the order it lists them.

        Raises :class:`PartSkippedError` when the file isn't valid.
        """
        if "hooks" not in data:
            raise PartSkippedError(Code.FIELD_MISSING, field="hooks")
        return cls.handlers(data["hooks"])

    @classmethod
    def inline(cls, data: Mapping[str, Any]) -> list[DeclaredHook]:
        """The handlers of an object that a manifest holds: the events themselves, or a hooks file's content."""
        return cls.handlers(data["hooks"] if isinstance(data.get("hooks"), dict) else data)

    @classmethod
    def handlers(cls, events: Any) -> list[DeclaredHook]:
        """The handlers of an object that maps each event to its groups."""
        if not isinstance(events, dict):
            raise PartSkippedError(Code.FIELD_OBJECT, field="hooks")
        found: list[DeclaredHook] = []
        groups = 0
        for event, listed in events.items():
            if not isinstance(event, str):
                raise PartSkippedError(Code.FIELD_VALUE, field="hooks")
            for group in cls._objects(listed):
                groups += 1
                matcher = group.get("matcher")
                if not isinstance(matcher, str | None):
                    raise PartSkippedError(Code.FIELD_STRING, field="matcher")
                handlers = cls._objects(group.get("hooks"))
                # A frontmatter's YAML aliases can repeat one list millions of times.
                if max(groups, len(found) + len(handlers)) > settings.MAX_FILES:
                    raise PluginRefusedError.too_large()
                for handler in handlers:
                    cls._check(handler)
                    found.append(DeclaredHook(event, matcher or "", handler))
        return found

    @staticmethod
    def _objects(value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            raise PartSkippedError(Code.FIELD_LIST, field="hooks")
        if not all(isinstance(item, dict) for item in value):
            raise PartSkippedError(Code.FIELD_OBJECT, field="hooks")
        return value

    @classmethod
    def _check(cls, handler: Mapping[str, Any]) -> None:
        if not isinstance(handler.get("type"), str):
            raise PartSkippedError(Code.FIELD_STRING, field="type")
        if handler["type"] != "command":
            return
        if not handler.get("command"):
            raise PartSkippedError(Code.FIELD_MISSING, field="command")
        for name in cls.STRINGS:
            if not isinstance(handler.get(name), str | None):
                raise PartSkippedError(Code.FIELD_STRING, field=name)
        for name in cls.BOOLEANS:
            if not isinstance(handler.get(name), bool | None):
                raise PartSkippedError(Code.FIELD_BOOLEAN, field=name)
        args = handler.get("args")
        if args is not None and not (isinstance(args, list) and all(isinstance(arg, str) for arg in args)):
            raise PartSkippedError(Code.FIELD_STRINGS, field="args")
        timeout = handler.get("timeout")
        if timeout is None:
            return
        if isinstance(timeout, bool) or not isinstance(timeout, int | float):
            raise PartSkippedError(Code.FIELD_NUMBER, field="timeout")
        if not 0 < timeout < math.inf:
            raise PartSkippedError(Code.FIELD_VALUE, field="timeout")
