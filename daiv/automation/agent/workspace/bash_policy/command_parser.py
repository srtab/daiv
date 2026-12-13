"""
Parable-backed adapter for parsing bash command strings into executable segments.

This module is the single point of integration with the Parable library.
All Parable-specific AST handling lives here; the rest of the codebase depends
only on the stable :class:`ExecutableSegment` interface. What a wrapper such as
``nohup`` or ``bash -c`` runs is read by :mod:`.command_wrappers`, and what bash
passes for a word by :mod:`.shell_words`.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import dropwhile

from parable import ParseError as ParableParseError
from parable import _looks_like_assignment
from parable import parse as _parable_parse

from automation.agent.workspace.bash_policy.command_wrappers import COMMAND_WRAPPERS, WrapperParseError
from automation.agent.workspace.bash_policy.shell_words import ShellWord, WordExpansionError


@dataclass(frozen=True)
class ExecutableSegment:
    """
    A normalized representation of one executable command within a compound input.

    Attributes:
        argv: The program, without its path, and its arguments, as bash passes them after brace
            expansion and quote removal. Leading variable assignments are dropped, so an
            assignment-only command (``FOO=1``) has an empty argv.
        raw: All of the command's words as written, joined by spaces, a wrapper's for the command
            it runs (for logging / diagnostics only).
    """

    argv: tuple[str, ...]
    raw: str

    @classmethod
    def of(cls, argv: tuple[str, ...], raw: str) -> ExecutableSegment:
        """The segment running *argv*, its program named without its path: ``/usr/bin/git`` is ``git``."""
        if argv:
            argv = (argv[0].rpartition("/")[2], *argv[1:])
        return cls(argv=argv, raw=raw)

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
    graph (across ``&&``, ``||``, ``;``, ``|`` operators, all nesting levels and
    command and process substitutions), and each command a wrapper runs is one more:
    ``nohup git push`` yields ``nohup git push`` and ``git push``. The caller
    should evaluate **every** segment before allowing execution.

    Args:
        command: The raw bash command string to parse.

    Returns:
        A non-empty list of :class:`ExecutableSegment` instances.

    Raises:
        CommandParseError: If Parable cannot parse the command or a script a wrapper runs,
            the result holds a construct the walker does not know, a command substitution
            Parable leaves as text, a word that expands into too many words, the command a
            wrapper runs cannot be told, or no executable command is found.
    """
    if not command or not command.strip():
        raise CommandParseError(command, "empty command")

    segments: list[ExecutableSegment] = []
    try:
        _walk_tree(_parse(command, command), command, segments)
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

_SUBSTITUTION_KINDS = frozenset({"cmdsub", "procsub"})

#: Text fields whose substitutions Parable parses elsewhere, or that run nothing.
#: Any other text field holding a command substitution fails closed.
_CHECKED_TEXT = frozenset({
    ("word", "value"),
    ("locale", "content"),
    ("arith-cmd", "raw_content"),
    ("ansi-c", "content"),
    ("comment", "text"),
    ("heredoc", "delimiter"),
})


def _parse(script: str, source: str) -> list:
    try:
        return _parable_parse(script)
    except ParableParseError as exc:
        raise CommandParseError(source, str(exc)) from exc
    except Exception as exc:
        raise CommandParseError(source, f"unexpected parser error: {exc}") from exc


def _walk_tree(nodes: list, source: str, out: list[ExecutableSegment]) -> None:
    for node in nodes:
        _walk(node, source, out)
        _walk_substitutions(node, source, out)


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
            argv = _expand(tuple(dropwhile(_looks_like_assignment, words)), source)
            segment = ExecutableSegment.of(argv, " ".join(words))
            out.append(segment)
            _walk_wrapped(segment, source, out)
    elif kind in _CHILD_FIELDS:
        for attr in _CHILD_FIELDS[kind]:
            child = _field(node, attr, source)
            for item in child if isinstance(child, list) else (child,):
                if item is not None:
                    _walk(item, source, out)
    elif kind not in _LEAF_KINDS:
        raise CommandParseError(source, f"unsupported shell construct: {kind}")


def _expand(words: tuple[str, ...], source: str) -> tuple[str, ...]:
    try:
        return tuple(word for raw in words for word in ShellWord(raw).expand())
    except WordExpansionError as exc:
        raise CommandParseError(source, str(exc)) from None


def _walk_wrapped(segment: ExecutableSegment, source: str, out: list[ExecutableSegment]) -> None:
    """Add the command *segment* runs through each wrapper around it, down to one that is none."""
    while segment.argv and (wrapper := COMMAND_WRAPPERS.get(segment.argv[0])) is not None:
        try:
            wrapped = wrapper.wrapped(segment.argv)
        except WrapperParseError as exc:
            raise CommandParseError(source, str(exc)) from None
        if wrapped is None:
            return
        if wrapped.script is not None:
            _walk_tree(_parse(wrapped.script, source), source, out)
            return
        segment = ExecutableSegment.of(wrapped.argv, segment.raw)
        out.append(segment)


def _walk_substitutions(node: object, source: str, out: list[ExecutableSegment]) -> None:
    """
    Walk the command of each command or process substitution anywhere under *node*.

    Raises:
        CommandParseError: When a text field outside :data:`_CHECKED_TEXT` holds a command substitution.
    """
    kind = getattr(node, "kind", None)
    for attr, value in vars(node).items():
        for item in value if isinstance(value, list) else (value,):
            if isinstance(item, str):
                if attr != "kind" and (kind, attr) not in _CHECKED_TEXT and _runs_a_command(node, item):
                    raise CommandParseError(source, _unchecked_substitution(kind))
            elif getattr(item, "kind", None) in _SUBSTITUTION_KINDS:
                _walk_tree([_field(item, "command", source)], source, out)
            elif hasattr(item, "kind"):
                _walk_substitutions(item, source, out)


def _runs_a_command(node: object, text: str) -> bool:
    """Whether *text* holds a ``$(`` or a backquote no backslash escapes; a quoted heredoc runs none."""
    if getattr(node, "kind", None) == "heredoc" and getattr(node, "quoted", False):
        return False
    idx = 0
    while idx < len(text):
        if text[idx] == "\\":
            idx += 2
        elif text[idx] == "`" or text.startswith("$(", idx):
            return True
        else:
            idx += 1
    return False


def _unchecked_substitution(kind: str | None) -> str:
    """The reason a command substitution Parable left as text in a *kind* node is refused."""
    if kind == "heredoc":
        return (
            "a command substitution in an unquoted heredoc cannot be checked; "
            "quote its delimiter (<<'EOF') to write the text as is"
        )
    return (
        "a command substitution inside ${…}, a case pattern or an arithmetic expression cannot be checked; "
        "run it as a command of its own"
    )


def _field(node: object, attr: str, source: str):
    try:
        return getattr(node, attr)
    except AttributeError:
        raise CommandParseError(source, f"{getattr(node, 'kind', None)} node has no {attr!r} field") from None
