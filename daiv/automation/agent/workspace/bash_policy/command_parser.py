"""
Parable-backed adapter for parsing bash command strings into executable segments.

All handling of Parable's tree lives here; the rest of the codebase depends
only on the stable :class:`ExecutableSegment` interface. What a wrapper such as
``nohup`` or ``bash -c`` runs is read by :mod:`.command_wrappers`, and what bash
passes for a word by :mod:`.shell_words`, which uses Parable's private helpers
for ``$'…'`` and for where a command substitution ends.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from itertools import dropwhile
from typing import TYPE_CHECKING

from parable import ParseError as ParableParseError
from parable import _looks_like_assignment
from parable import parse as _parable_parse

from automation.agent.workspace.bash_policy.command_wrappers import COMMAND_WRAPPERS, WrapperParseError
from automation.agent.workspace.bash_policy.shell_words import ExpansionBudget, ShellWord, WordExpansionError

if TYPE_CHECKING:
    from collections.abc import Iterator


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
            Parable leaves as text, words that expand into too many words, the command a
            wrapper runs cannot be told, a script is read from a pipe, a file descriptor or a
            command's output, or no executable command is found.
    """
    if not command or not command.strip():
        raise CommandParseError(command, "empty command")

    try:
        segments = CommandWalker(command).walk()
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

_PARAM_KINDS = frozenset({"param", "param-len", "param-indirect"})

_HEREDOC_ESCAPE = re.compile(r"\\([$`\\\n])")

_DESCRIPTOR_PATH = re.compile(r"(?:^|/)(?:stdin|fd/\d+)$|^/dev/(?:tcp|udp)/")

_UNREADABLE_SCRIPT = (
    "a script read from a pipe, a file descriptor or a command's output cannot be checked; "
    "pass the script itself with -c or a here-string"
)


class CommandWalker:
    """
    Walks Parable's tree of one command string into the segments it runs.

    Its methods raise :class:`CommandParseError` for *source* when a part of it cannot be checked.
    """

    def __init__(self, source: str) -> None:
        self.source = source
        self.segments: list[ExecutableSegment] = []
        self.expansion_budget = ExpansionBudget()

    def walk(self) -> list[ExecutableSegment]:
        """The segments the command string runs, in the order they are found."""
        self._walk_tree(self._parse(self.source))
        return self.segments

    def _parse(self, script: str) -> list:
        try:
            return _parable_parse(script)
        except ParableParseError as exc:
            raise CommandParseError(self.source, str(exc)) from exc
        except Exception as exc:
            raise CommandParseError(self.source, f"unexpected parser error: {exc}") from exc

    def _walk_tree(self, nodes: list) -> None:
        for node in nodes:
            self._walk(node)
            self._walk_substitutions(node)

    def _walk(self, node: object) -> None:
        """
        Dispatch on node kind.

        Raises:
            CommandParseError: On an unknown kind or a missing field, so Parable drift blocks commands.
        """
        kind = getattr(node, "kind", None)

        if kind == "command":
            words = tuple(self._field(word, "value") for word in self._field(node, "words"))
            if words:
                argv = self._expand(tuple(dropwhile(_looks_like_assignment, words)))
                segment = ExecutableSegment.of(argv, " ".join(words))
                self.segments.append(segment)
                self._walk_wrapped(segment, self._field(node, "redirects"))
        elif kind in _CHILD_FIELDS:
            for attr in _CHILD_FIELDS[kind]:
                child = self._field(node, attr)
                for item in child if isinstance(child, list) else (child,):
                    if item is not None:
                        self._walk(item)
        elif kind not in _LEAF_KINDS:
            raise CommandParseError(self.source, f"unsupported shell construct: {kind}")

    def _expand(self, words: tuple[str, ...]) -> tuple[str, ...]:
        try:
            return tuple(word for raw in words for word in ShellWord(raw).expand(self.expansion_budget))
        except WordExpansionError as exc:
            raise CommandParseError(self.source, str(exc)) from None

    def _walk_wrapped(self, segment: ExecutableSegment, redirects: list) -> None:
        """Add the command *segment*, whose input *redirects* set, runs through each wrapper around it."""
        while segment.argv and (wrapper := COMMAND_WRAPPERS.get(segment.argv[0])) is not None:
            try:
                wrapped = wrapper.wrapped(segment.argv)
            except WrapperParseError as exc:
                raise CommandParseError(self.source, str(exc)) from None
            if wrapped is None:
                return
            if wrapped.script_file is not None:
                self._check_script_file(wrapped.script_file)
                return
            if not wrapped.argv:
                script = self._input_script(redirects) if wrapped.reads_stdin else wrapped.script
                if script is not None:
                    self._walk_tree(self._parse(script))
                return
            segment = ExecutableSegment.of(wrapped.argv, segment.raw)
            self.segments.append(segment)

    def _input_script(self, redirects: list) -> str | None:
        """
        The script a shell reads from its input: the text, as bash passes it, of the last here-string or
        heredoc *redirects* give it, or ``None`` when it reads a file, as ``bash script.sh`` does.

        Raises:
            CommandParseError: When its input is a pipe, a file descriptor, or a command's output,
                including a here-string holding a command substitution.
        """
        if stdin_redirects := [redirect for redirect in redirects if self._redirect_fd(redirect) == 0]:
            stdin = stdin_redirects[-1]
            if self._field(stdin, "kind") == "heredoc":
                content = self._field(stdin, "content")
                if self._field(stdin, "quoted"):
                    return content
                return _HEREDOC_ESCAPE.sub(lambda match: "" if match[1] == "\n" else match[1], content)
            op = self._field(stdin, "op").lstrip("0123456789")
            target = self._field(stdin, "target")
            text = ShellWord(self._field(target, "value")).unquoted()
            if op == "<<<" and next(self._substitutions(target), None) is None:
                return text
            if op in ("<", "<>"):
                self._check_script_file(text)
                return None
        raise CommandParseError(self.source, _UNREADABLE_SCRIPT)

    def _check_script_file(self, path: str) -> None:
        """
        Check that *path*, a script file a shell or ``source`` runs, is a file the policy may leave unread.

        Raises:
            CommandParseError: When *path* is a substitution, or names a file descriptor or a socket.
        """
        if (
            path.startswith(("<(", ">(", "&"))
            or "$(" in path
            or "`" in path
            or _DESCRIPTOR_PATH.search(posixpath.normpath(path))
        ):
            raise CommandParseError(self.source, _UNREADABLE_SCRIPT)

    def _redirect_fd(self, redirect: object) -> int | None:
        """The file descriptor *redirect* sets, or ``None`` when a variable names it (``{fd}<file``)."""
        op = "<<" if self._field(redirect, "kind") == "heredoc" else self._field(redirect, "op")
        bare = op.lstrip("0123456789")
        if bare != op:
            return int(op[: len(op) - len(bare)])
        if (fd := self._field(redirect, "fd")) != -1:
            return fd
        if bare.startswith("{"):
            return None
        return 0 if bare.startswith("<") else 1

    def _walk_substitutions(self, node: object) -> None:
        """Walk the command of each command or process substitution anywhere under *node*."""
        for substitution in self._substitutions(node):
            self._walk_tree([self._field(substitution, "command")])

    def _substitutions(self, node: object, quotes_protect: bool = False) -> Iterator[object]:
        """
        Each command or process substitution anywhere under *node*, but not inside another.

        Args:
            quotes_protect: Whether *node* is a part of a word that holds no double quote.

        Raises:
            CommandParseError: When a text field outside :data:`_CHECKED_TEXT` holds a command substitution.
        """
        kind = getattr(node, "kind", None)
        parts_protect = kind == "word" and '"' not in self._field(node, "value")
        for attr, value in vars(node).items():
            for item in value if isinstance(value, list) else (value,):
                if isinstance(item, str):
                    if (
                        attr != "kind"
                        and (kind, attr) not in _CHECKED_TEXT
                        and self._runs_a_command(node, item, quotes_protect)
                    ):
                        raise CommandParseError(self.source, self._unchecked_substitution(kind))
                elif getattr(item, "kind", None) in _SUBSTITUTION_KINDS:
                    yield item
                elif hasattr(item, "kind"):
                    yield from self._substitutions(item, parts_protect)

    @staticmethod
    def _runs_a_command(node: object, text: str, quotes_protect: bool) -> bool:
        """
        Whether *text* holds a ``$(`` or a backquote that no backslash escapes, nor single quotes in
        a case pattern or a ``${…}`` that *quotes_protect*; a quoted heredoc runs none.
        """
        if "`" not in text and "$(" not in text:
            return False
        kind = getattr(node, "kind", None)
        if kind == "heredoc" and getattr(node, "quoted", False):
            return False
        single_quotes = '"' not in text and (kind == "pattern" or (kind in _PARAM_KINDS and quotes_protect))
        idx = 0
        while idx < len(text):
            if text[idx] == "\\":
                idx += 2
            elif text[idx] == "'" and single_quotes and (end := text.find("'", idx + 1)) >= 0:
                idx = end + 1
            elif text[idx] == "`" or text.startswith("$(", idx):
                return True
            else:
                idx += 1
        return False

    @staticmethod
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

    def _field(self, node: object, attr: str):
        try:
            return getattr(node, attr)
        except AttributeError:
            raise CommandParseError(self.source, f"{getattr(node, 'kind', None)} node has no {attr!r} field") from None
