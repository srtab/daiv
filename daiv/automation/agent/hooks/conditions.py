from __future__ import annotations

import posixpath
import re
import shlex
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import regex
from wcmatch import glob as wcglob

from automation.agent.constants import EXTRA_REPOS_PATH, REPO_PATH
from automation.agent.workspace.bash_policy.command_parser import CommandParseError, parse_command

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from automation.agent.hooks.tools import ToolCall


_QUOTING = re.compile(r"""['"\\]""")


class UndecidedError(Exception):
    """DAIV can't tell whether a rule fits a call."""


class HookCondition:
    """A hook's ``if``: one permission rule of Claude Code, ``Tool`` or ``Tool(pattern)``.

    It only narrows the matcher, so whatever DAIV can't read or evaluate fits. As in Claude Code, it goes by what the
    call says: ``Bash(rm *)`` doesn't fit ``bash -c 'rm x'``, nor a path rule a symbolic link to the path.
    """

    _RULE = re.compile(r"([^()\s]+)(?:\((.*)\))?", re.DOTALL)
    # Rules on a parameter, such as ``Agent(model:opus)``. A plugin's skill or agent has a colon in its name too.
    _PARAMETER = re.compile(
        r"(args|command|content|description|dangerouslyDisableSandbox|file_path|isolation|limit|mode|model|name"
        r"|new_string|offset|old_string|pages|prompt|replace_all|run_in_background|skill|subagent_type|team_name"
        r"|timeout)\s*:"
    )
    _FILE_TOOLS = frozenset({"Read", "Write", "Edit"})

    def __init__(self, rule: str) -> None:
        self._rule = rule.strip()

    def fits(self, call: ToolCall) -> bool:
        if not self._rule:
            return True
        rule = self._RULE.fullmatch(self._rule)
        if rule is None:
            return True
        name, pattern = rule[1], rule[2]
        try:
            if not self._names_tool(name, pattern, call):
                return False
            return pattern is None or pattern.strip() in ("", "*", ":*") or self._fits(pattern.strip(), call)
        except UndecidedError:
            return True

    @staticmethod
    def _names_tool(name: str, pattern: str | None, call: ToolCall) -> bool:
        if any(fnmatchcase(known, name) for known in call.names):
            return True
        if name.startswith("mcp__") and call.names[0].startswith(f"{name}__"):
            return True
        # Claude Code holds a path rule for the tools that write or read alike.
        alike = {"Edit": ("Write",), "Read": ("Grep", "Glob", "LS")}.get(name, ())
        return pattern is not None and call.names[0] in alike

    def _fits(self, pattern: str, call: ToolCall) -> bool:
        tool = call.names[0]
        if self._PARAMETER.match(pattern):
            raise UndecidedError
        if tool == "Bash":
            return BashPattern(pattern).fits(self._text(call.input.get("command")), call.commands)
        if tool in self._FILE_TOOLS:
            return PathPattern(pattern).fits(self._text(call.input.get("file_path")))
        if tool == "WebFetch" and pattern.startswith("domain:"):
            return self._fits_domain(pattern.removeprefix("domain:"), self._text(call.input.get("url")))
        if tool == "Skill":
            return self._fits_skill(pattern, call)
        if tool == "Agent":
            # Claude Code's ``Explore`` is DAIV's ``explore``.
            return Wildcards(pattern.casefold()).match(self._text(call.input.get("subagent_type")).casefold())
        raise UndecidedError

    @staticmethod
    def _text(value: Any) -> str:
        if not isinstance(value, str):
            raise UndecidedError
        return value

    @classmethod
    def _fits_skill(cls, pattern: str, call: ToolCall) -> bool:
        skill = cls._text(call.input.get("skill")).removeprefix("/")
        line = f"{skill} {call.input.get('args') or ''}".strip()
        patterns = Wildcards(pattern.removeprefix("/"))
        return patterns.match(skill) or patterns.match(line)

    @staticmethod
    def _fits_domain(pattern: str, url: str) -> bool:
        try:
            host = urlsplit(url).hostname
        except ValueError:
            raise UndecidedError from None
        if not host:
            raise UndecidedError
        host, pattern = host.rstrip("."), pattern.strip().lower().rstrip(".")
        if pattern == "*":
            return True
        if pattern.startswith("*."):
            return "*" in pattern[1:] or host.endswith(pattern[1:])
        labels, wanted = host.split("."), pattern.split(".")
        return len(labels) == len(wanted) and all(map(fnmatchcase, labels, wanted, strict=True))


class Wildcards:
    """A pattern in which each ``*`` stands for any text; ``x *`` and ``x:*`` also fit ``x`` alone."""

    def __init__(self, pattern: str) -> None:
        if pattern.endswith(":*"):
            pattern = f"{pattern[:-2]} *"
        self.pattern = pattern
        self._parts = pattern.split("*")

    def match(self, text: str) -> bool:
        if len(self._parts) == 1:
            return text == self.pattern
        if len(self._parts) == 2 and self._parts[1] == "" and text == self._parts[0].rstrip():
            return True
        first, *middle, last = self._parts
        if len(text) < len(first) + len(last) or not text.startswith(first) or not text.endswith(last):
            return False
        at, end = len(first), len(text) - len(last)
        for part in middle:
            found = text.find(part, at, end)
            if found < 0:
                return False
            at = found + len(part)
        return True


class BashPattern:
    """The pattern of a ``Bash`` rule, which fits a command when it fits one of the commands in it."""

    WRAPPERS = frozenset({"builtin", "command", "nice", "nohup", "noglob", "stdbuf", "time", "timeout", "xargs"})
    MAX_STARTS = 64
    _EXPANSION = re.compile(r"[$`]|[<>]\(")
    _UNREADABLE = re.compile(r"\\\*|[$`()<>|;&\n]")
    _SUBSTITUTION = re.compile(r"\$\(|[<>]\(|`")
    _DOUBLE_QUOTED = r'"(?:[^"\\`$]|\$(?!\())*+"'
    # A body with anything that needs a shell's own reading, such as a nested substitution, isn't matched.
    _BODY = re.compile(
        rf"""(?:\$|[<>])\((?!\()((?:[^()'"\\`#]|'[^']*+'|{_DOUBLE_QUOTED})*+)\)|`((?:[^`\\#'"]|'[^']*+'|{_DOUBLE_QUOTED})*+)`"""
    )
    _DYNAMIC_NAME = re.compile(r"[$`*?{~]|\[.")

    def __init__(self, pattern: str) -> None:
        if self._UNREADABLE.search(pattern):
            raise UndecidedError
        self._wildcards = Wildcards(" ".join(pattern.split()))
        words = self._wildcards.pattern.split()
        self._says_more_than_a_name = words[0].startswith("*") or words[1:] not in ([], ["*"])

    def fits(self, command: str, commands: frozenset[str] | None) -> bool:
        """Whether it fits ``command``, whose :meth:`commands_in` are ``commands``."""
        if commands is None or (self._says_more_than_a_name and self._EXPANSION.search(command)):
            return True
        return any(map(self._wildcards.match, commands))

    @classmethod
    def commands_in(cls, command: str) -> frozenset[str] | None:
        """The commands in ``command``, in each form a pattern may fit; ``None`` when DAIV can't tell."""
        try:
            texts = [command, *cls._substituted(command)]
            return frozenset(" ".join(candidate.split()) for text in texts for candidate in cls._candidates(text))
        except CommandParseError, UndecidedError:
            return None

    @classmethod
    def _candidates(cls, command: str) -> Iterator[str]:
        for segment in parse_command(command):
            yield segment.raw
            unquoted = cls._unquoted(segment.argv)
            for start in cls._starts(unquoted):
                yield " ".join(segment.argv[start:])
                yield " ".join(unquoted[start:])

    @classmethod
    def _starts(cls, argv: list[str]) -> Iterable[int]:
        """Where a command can start in ``argv``: at its first word, and after a wrapper such as ``timeout 5`` at every
        word that may follow the wrapper's own arguments."""
        starts, waiting = set(), [0] if argv else []
        while waiting:
            start = waiting.pop()
            if start in starts or start >= len(argv):
                continue
            starts.add(start)
            if len(starts) > cls.MAX_STARTS:
                raise UndecidedError
            name = argv[start]
            if name != "[[" and cls._DYNAMIC_NAME.search(name):
                raise UndecidedError
            if name not in cls.WRAPPERS:
                continue
            following = argv[start + 1 :]
            if name == "command" and following and following[0].startswith(("-v", "-V")):
                continue
            if name == "xargs" and following and following[0].startswith("-"):
                continue
            waiting.append(start + 1)
            for index, word in enumerate(following, start=start + 1):
                if not (word.startswith("-") or word.lstrip(".")[:1].isdigit() or argv[index - 1].startswith("-")):
                    break
                waiting.append(index + 1)
        return sorted(starts)

    @staticmethod
    def _unquoted(words: tuple[str, ...]) -> list[str]:
        try:
            return ["".join(shlex.split(word)) if _QUOTING.search(word) else word for word in words]
        except ValueError:
            raise UndecidedError from None

    @classmethod
    def _substituted(cls, command: str) -> list[str]:
        """The commands inside the ``$()``, backticks and process substitutions of ``command``."""
        if not cls._SUBSTITUTION.search(command):
            return []
        if "<<" in command or "$'" in command:
            raise UndecidedError
        bodies, at, in_double_quotes = [], 0, False
        while at < len(command):
            character = command[at]
            if character == "\\":
                at += 2
            elif character == "'" and not in_double_quotes:
                at = command.find("'", at + 1) + 1
                if not at:
                    raise UndecidedError
            elif character == "#" and not in_double_quotes:
                raise UndecidedError
            elif cls._SUBSTITUTION.match(command, at) and not (in_double_quotes and character in "<>"):
                body = cls._BODY.match(command, at)
                if body is None:
                    raise UndecidedError
                bodies.append(body[1] or body[2] or "")
                at = body.end()
            else:
                in_double_quotes ^= character == '"'
                at += 1
        return [body for body in bodies if body.strip()]


class PathPattern:
    """The pattern of a file tool's rule, as in a ``.gitignore`` file but from the repository's root: ``//x`` is an
    absolute path, and a name without a slash fits at any depth."""

    FLAGS = wcglob.GLOBSTAR | wcglob.DOTGLOB | wcglob.FORCEUNIX
    MAX_LENGTH = 1000
    TIMEOUT_SECONDS = 0.1

    def __init__(self, pattern: str) -> None:
        self._pattern = pattern

    def fits(self, path: str) -> bool:
        pattern = self._pattern
        if pattern.startswith(("!", "~", "#")) or "\\" in pattern or len(pattern) > self.MAX_LENGTH:
            raise UndecidedError
        # The file tools read a backslash as a slash.
        if ".." in path.split("/") or "\\" in path or not path.startswith("/"):
            raise UndecidedError
        path = posixpath.normpath(re.sub("/+", "/", path))
        if pattern.startswith("//"):
            whole = pattern[1:]
        else:
            relative = pattern.removeprefix("./")
            is_name = "/" not in relative.rstrip("/")
            # An extra repository's own path has any number of folders, so there a pattern fits at any depth.
            root = f"{EXTRA_REPOS_PATH}/**" if path.startswith(f"{EXTRA_REPOS_PATH}/") else REPO_PATH
            whole = f"{root}/{'**/' if is_name and relative == pattern else ''}{relative.lstrip('/')}"
        whole = whole.rstrip("/")
        translated, _excluded = wcglob.translate([whole, f"{whole}/**"], flags=self.FLAGS)
        try:
            return any(regex.search(each, path, timeout=self.TIMEOUT_SECONDS, concurrent=True) for each in translated)
        except TimeoutError, regex.error:
            raise UndecidedError from None
