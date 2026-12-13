"""
Parable-backed adapter for parsing bash command strings into executable segments.

This module is the single point of integration with the Parable library.
All Parable-specific AST handling lives here; the rest of the codebase depends
only on the stable :class:`ExecutableSegment` interface. What a wrapper such as
``nohup`` or ``bash -c`` runs is read by :mod:`.command_wrappers`.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import dropwhile

from parable import ParseError as ParableParseError
from parable import _looks_like_assignment
from parable import parse as _parable_parse

from automation.agent.workspace.bash_policy.command_wrappers import COMMAND_WRAPPERS, WrapperParseError


@dataclass(frozen=True)
class ExecutableSegment:
    """
    A normalized representation of one executable command within a compound input.

    Attributes:
        argv: The command name and its arguments, with leading variable assignments
            dropped, so an assignment-only command (``FOO=1``) has an empty argv.
        raw: All of the command's words joined by spaces, a wrapper's for the command it runs
            (for logging / diagnostics only).
    """

    argv: tuple[str, ...]
    raw: str

    @property
    def name(self) -> str:
        """The executable name (argv[0])."""
        return self.argv[0] if self.argv else ""


class CommandParseError(Exception):
    """Raised when Parable cannot parse the given command string."""

    def __init__(self, command: str, reason: str) -> None:
        self.command = command
        self.reason = reason
        super().__init__(f"Failed to parse command: {reason}")


def parse_command(command: str) -> list[ExecutableSegment]:
    """
    Parse *command* into a flat list of executable segments using Parable.

    Each segment corresponds to one simple command reachable in the execution
    graph (across ``&&``, ``||``, ``;``, ``|`` operators and all nesting
    levels except substitutions), and each command a wrapper runs is one more:
    ``nohup git push`` yields ``nohup git push`` and ``git push``. The caller
    should evaluate **every** segment before allowing execution.

    Args:
        command: The raw bash command string to parse.

    Returns:
        A non-empty list of :class:`ExecutableSegment` instances.

    Raises:
        CommandParseError: If Parable cannot parse the command or a script a wrapper runs,
            the result holds a construct the walker does not know, the command a wrapper
            runs cannot be told, or no executable command is found.
    """
    if not command or not command.strip():
        raise CommandParseError(command, "empty command")

    segments: list[ExecutableSegment] = []
    try:
        for node in _parse(command, command):
            _walk(node, command, segments)
    except RecursionError:
        raise CommandParseError(command, "commands nest too deeply") from None

    if not segments:
        raise CommandParseError(command, "no executable commands found after parsing")

    return segments


# ---------------------------------------------------------------------------
# Internal AST traversal helpers
# ---------------------------------------------------------------------------


_CHILD_FIELDS: dict[str, tuple[str, ...]] = {
    "pipeline": ("commands",),
    "list": ("parts",),
    "if": ("condition", "then_body", "else_body"),
    "while": ("condition", "body"),
    "until": ("condition", "body"),
    "for": ("body",),
    "for-arith": ("body",),
    "select": ("body",),
    "case": ("patterns",),
    "pattern": ("body",),
    "brace-group": ("body",),
    "subshell": ("body",),
    "function": ("body",),
    "negation": ("pipeline",),
    "time": ("pipeline",),
    "coproc": ("command",),
}

#: Kinds with no child command nodes; listing a kind that has them hides those commands from the policy.
_LEAF_KINDS = frozenset({"operator", "pipe-both", "empty", "comment", "redirect", "arith-cmd", "cond-expr"})


def _parse(script: str, source: str) -> list:
    try:
        return _parable_parse(script)
    except ParableParseError as exc:
        raise CommandParseError(source, str(exc)) from exc
    except Exception as exc:
        raise CommandParseError(source, f"unexpected parser error: {exc}") from exc


def _walk(node: object, source: str, out: list[ExecutableSegment]) -> None:
    """
    Dispatch on node kind.

    Raises:
        CommandParseError: On an unknown kind or a missing field, so Parable drift blocks commands.
    """
    kind = getattr(node, "kind", None)

    if kind == "command":
        words = tuple(_field(word, "value", source) for word in _field(node, "words", source))
        if words:
            argv = tuple(dropwhile(_looks_like_assignment, words))
            out.append(ExecutableSegment(argv=argv, raw=" ".join(words)))
            _walk_wrapped(argv, " ".join(words), source, out)
    elif kind in _CHILD_FIELDS:
        for attr in _CHILD_FIELDS[kind]:
            child = _field(node, attr, source)
            for item in child if isinstance(child, list) else (child,):
                if item is not None:
                    _walk(item, source, out)
    elif kind not in _LEAF_KINDS:
        raise CommandParseError(source, f"unsupported shell construct: {kind}")


def _walk_wrapped(argv: tuple[str, ...], raw: str, source: str, out: list[ExecutableSegment]) -> None:
    """Add the command *argv* runs through each wrapper around it, down to one that is none."""
    while argv and (wrapper := COMMAND_WRAPPERS.get(argv[0])) is not None:
        try:
            wrapped = wrapper.wrapped(argv)
        except WrapperParseError as exc:
            raise CommandParseError(source, str(exc)) from None
        if wrapped is None:
            return
        if wrapped.script is not None:
            for node in _parse(wrapped.script, source):
                _walk(node, source, out)
            return
        argv = wrapped.argv
        out.append(ExecutableSegment(argv=argv, raw=raw))


def _field(node: object, attr: str, source: str):
    try:
        return getattr(node, attr)
    except AttributeError:
        raise CommandParseError(source, f"{getattr(node, 'kind', None)} node has no {attr!r} field") from None
