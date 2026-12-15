"""
The commands that command wrappers run.

A wrapper such as ``nohup``, ``timeout`` or ``bash -c`` runs a command given in its operands, so
``nohup git push`` runs ``git push`` and the command policy must check that too. Each wrapper reads
its own options the way its getopt does. An option it does not know fails closed: it might take a
value, so where the wrapped command starts cannot be told.

Words come after quote removal, so the script ``bash -c 'git push'`` runs is its word, ``git push``,
which the parser parses in turn.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from itertools import dropwhile

_INFO_FLAGS = frozenset({"--help", "--version"})


class WrapperParseError(Exception):
    """The command a wrapper runs cannot be told from its words."""

    def __init__(self, program: str, reason: str) -> None:
        super().__init__(f"cannot tell which command {program} runs: {reason}")


@dataclass(frozen=True)
class WrappedCommand:
    """
    What a wrapper runs.

    Attributes:
        argv: The words of the command it runs directly.
        script: The shell script it runs (``bash -c``, ``eval``).
        script_file: The file it runs as a shell script (``bash script.sh``, ``source script.sh``).
        reads_stdin: Whether it runs the script on its input (``bash -s``, ``sudo -s``).
    """

    argv: tuple[str, ...] = ()
    script: str | None = None
    script_file: str | None = None
    reads_stdin: bool = False


@dataclass(frozen=True)
class Options:
    """
    A program's options, as getopt reads them. ``--help`` and ``--version`` are always flags.

    Attributes:
        short_flags: Short options that take no value.
        short_values: Short options that take a value, attached or in the next word.
        short_optional: Short options whose value, if any, is attached.
        long_flags: Long options that take no value, and exact words read as such.
        long_values: Long options that take a value, after ``=`` or in the next word.
        long_optional: Long options whose value, if any, follows ``=``.
    """

    short_flags: str = ""
    short_values: str = ""
    short_optional: str = ""
    long_flags: frozenset[str] = frozenset()
    long_values: frozenset[str] = frozenset()
    long_optional: frozenset[str] = frozenset()

    def read(
        self, program: str, words: tuple[str, ...], *, permute: bool = False
    ) -> tuple[int, list[tuple[str, str | None]]]:
        """
        Read the options in *words*, the arguments after *program*'s name.

        Args:
            program: The wrapper's name, for error messages.
            words: The wrapper's arguments.
            permute: Read options past operands, as getopt does without a leading ``+``.

        Returns:
            The index of the first operand (``len(words)`` with *permute*), and each option read with its value.

        Raises:
            WrapperParseError: On an option it does not know, or one missing its value.
        """
        read: list[tuple[str, str | None]] = []
        idx = 0
        while idx < len(words):
            word = words[idx]
            if word == "--":
                return idx + 1, read
            if word in self.long_flags or word in _INFO_FLAGS:
                read.append((word, None))
                idx += 1
            elif word.startswith("--"):
                idx = self._read_long(program, words, idx, read)
            elif word.startswith("-") and word != "-":
                idx = self._read_short(program, words, idx, read)
            elif permute:
                idx += 1
            else:
                return idx, read
        return idx, read

    def _read_long(self, program: str, words: tuple[str, ...], idx: int, read: list[tuple[str, str | None]]) -> int:
        name, eq, value = words[idx].partition("=")
        if name in self.long_optional:
            read.append((name, value if eq else None))
            return idx + 1
        if name not in self.long_values:
            raise WrapperParseError(program, f"unknown option {words[idx]!r}")
        if not eq:
            idx += 1
            value = self._value(program, name, words, idx)
        read.append((name, value))
        return idx + 1

    def _read_short(self, program: str, words: tuple[str, ...], idx: int, read: list[tuple[str, str | None]]) -> int:
        word = words[idx]
        for pos, letter in enumerate(word[1:], start=1):
            name = f"-{letter}"
            if letter in self.short_flags:
                read.append((name, None))
            elif letter in self.short_optional:
                read.append((name, word[pos + 1 :] or None))
                break
            elif letter in self.short_values:
                value = word[pos + 1 :]
                if not value:
                    idx += 1
                    value = self._value(program, name, words, idx)
                read.append((name, value))
                break
            else:
                raise WrapperParseError(program, f"unknown option {name!r}")
        return idx + 1

    @staticmethod
    def _value(program: str, name: str, words: tuple[str, ...], idx: int) -> str:
        if idx >= len(words):
            raise WrapperParseError(program, f"option {name!r} needs a value")
        return words[idx]


class CommandWrapper(ABC):
    """A program that runs a command given in its arguments."""

    @abstractmethod
    def wrapped(self, argv: tuple[str, ...]) -> WrappedCommand | None:
        """
        The command *argv*, a call of this wrapper, runs.

        Returns:
            The command, or ``None`` when *argv* runs none.

        Raises:
            WrapperParseError: When the words do not tell which command it runs.
        """


@dataclass(frozen=True)
class OptionsWrapper(CommandWrapper):
    """
    A wrapper that reads getopt-style options.

    Attributes:
        options: Its options.
    """

    options: Options = field(default_factory=Options)


@dataclass(frozen=True)
class PrefixWrapper(OptionsWrapper):
    """
    A wrapper called as ``NAME [OPTION]... [OPERAND]... [VAR=VALUE]... COMMAND [ARG]...``.

    Its options end at the first word that is not one.

    Attributes:
        operands: How many operands come before the command, such as ``timeout``'s duration.
        assignments: Whether ``VAR=VALUE`` words come before the command, as for ``env``.
        listing: Options after which it runs nothing, such as ``command -v``.
        shell_options: Options after which it runs the command through a shell, or a shell on its input
            when given no command, such as ``sudo -s``.
        shell_by_default: Whether it runs a shell on its input when given no command, as ``chroot DIR`` does.
    """

    operands: int = 0
    assignments: bool = False
    listing: frozenset[str] = frozenset()
    shell_options: frozenset[str] = frozenset()
    shell_by_default: bool = False

    def wrapped(self, argv: tuple[str, ...]) -> WrappedCommand | None:
        if (command := self._command_words(argv)) is None:
            return None
        options, words = command
        if options & self.shell_options:
            return WrappedCommand(script=" ".join(words)) if words else WrappedCommand(reads_stdin=True)
        if words:
            return WrappedCommand(argv=words)
        return WrappedCommand(reads_stdin=True) if self.shell_by_default else None

    def _command_words(self, argv: tuple[str, ...]) -> tuple[frozenset[str], tuple[str, ...]] | None:
        """The options read and the words of the command, or ``None`` when an option makes it run none."""
        start, read = self.options.read(argv[0], argv[1:])
        options = frozenset(name for name, _ in read)
        if options & (self.listing | _INFO_FLAGS):
            return None
        words = argv[1 + start + self.operands :]
        if self.assignments:
            words = tuple(dropwhile(lambda word: "=" in word, words))
        return options, words


@dataclass(frozen=True)
class FlockWrapper(PrefixWrapper):
    """``flock``, which runs ``FILE COMMAND [ARG]...`` or ``FILE -c SCRIPT``."""

    def wrapped(self, argv: tuple[str, ...]) -> WrappedCommand | None:
        if (command := self._command_words(argv)) is None:
            return None
        _, words = command
        if words[:1] not in (("-c",), ("--command",)):
            return WrappedCommand(argv=words) if words else None
        if len(words) < 2:
            raise WrapperParseError(argv[0], f"{words[0]!r} needs a value")
        return WrappedCommand(script=words[1])


@dataclass(frozen=True)
class ShellWrapper(CommandWrapper):
    """
    A shell, which runs the script its first operand holds when called with ``-c``, the script on
    its input when called with ``-s`` or no operand, and otherwise the script file its first operand names.

    Its short options are any letters after ``-`` or ``+``: ``o`` and ``O`` take the next word as their value.
    """

    long_flags: frozenset[str] = frozenset({
        "--debug",
        "--debugger",
        "--dump-po-strings",
        "--dump-strings",
        "--login",
        "--noediting",
        "--noprofile",
        "--norc",
        "--posix",
        "--pretty-print",
        "--restricted",
        "--verbose",
    })
    long_values: frozenset[str] = frozenset({"--init-file", "--rcfile"})

    def wrapped(self, argv: tuple[str, ...]) -> WrappedCommand | None:
        program = argv[0]
        command_mode = stdin_mode = False
        idx = 1
        while idx < len(argv):
            word = argv[idx]
            if word in ("--", "-"):
                idx += 1
                break
            if word in _INFO_FLAGS:
                return None
            if word in self.long_flags:
                idx += 1
            elif word in self.long_values:
                idx += 2
            elif word.startswith("--"):
                raise WrapperParseError(program, f"unknown option {word!r}")
            elif word[:1] in ("-", "+") and len(word) > 1:
                command_mode = command_mode or "c" in word
                stdin_mode = stdin_mode or "s" in word
                idx += 1 + sum(letter in "oO" for letter in word[1:])
            else:
                break
        if command_mode:
            return WrappedCommand(script=argv[idx]) if idx < len(argv) else None
        if stdin_mode or idx >= len(argv):
            return WrappedCommand(reads_stdin=True)
        return WrappedCommand(script_file=argv[idx])


@dataclass(frozen=True)
class EvalWrapper(CommandWrapper):
    """``eval``, which runs its arguments joined by spaces as a script."""

    def wrapped(self, argv: tuple[str, ...]) -> WrappedCommand | None:
        words = argv[2:] if argv[1:2] == ("--",) else argv[1:]
        if not words:
            return None
        return WrappedCommand(script=" ".join(words))


@dataclass(frozen=True)
class SourceWrapper(CommandWrapper):
    """``source`` and ``.``, which run the script file their first operand names in the current shell."""

    def wrapped(self, argv: tuple[str, ...]) -> WrappedCommand | None:
        operands = argv[2:] if argv[1:2] == ("--",) else argv[1:]
        return WrappedCommand(script_file=operands[0]) if operands else None


@dataclass(frozen=True)
class TrapWrapper(OptionsWrapper):
    """``trap``, which runs its first operand as a script when a signal the others name arrives."""

    def wrapped(self, argv: tuple[str, ...]) -> WrappedCommand | None:
        start, read = self.options.read(argv[0], argv[1:])
        operands = argv[1 + start :]
        if read or len(operands) < 2 or operands[0] in ("", "-"):
            return None
        return WrappedCommand(script=operands[0])


@dataclass(frozen=True)
class AliasWrapper(OptionsWrapper):
    """``alias``, whose ``NAME=VALUE`` definitions run as scripts where a later command uses them."""

    def wrapped(self, argv: tuple[str, ...]) -> WrappedCommand | None:
        start, _ = self.options.read(argv[0], argv[1:])
        values = [word.partition("=")[2] for word in argv[1 + start :] if "=" in word]
        return WrappedCommand(script="\n".join(values)) if values else None


@dataclass(frozen=True)
class ScriptWrapper(OptionsWrapper):
    """``script``, which runs the script its last ``-c`` or ``--command`` holds, wherever the option is."""

    def wrapped(self, argv: tuple[str, ...]) -> WrappedCommand | None:
        _, read = self.options.read(argv[0], argv[1:], permute=True)
        scripts = [value for name, value in read if name in ("-c", "--command")]
        return WrappedCommand(script=scripts[-1]) if scripts else None


_SHELL = ShellWrapper()

COMMAND_WRAPPERS: dict[str, CommandWrapper] = {
    "nohup": PrefixWrapper(),
    "setsid": PrefixWrapper(Options(short_flags="cfwVh", long_flags=frozenset({"--ctty", "--fork", "--wait"}))),
    "env": PrefixWrapper(
        Options(
            short_flags="0iv",
            short_values="uCa",
            long_flags=frozenset({"-", "--ignore-environment", "--null", "--debug", "--list-signal-handling"}),
            long_values=frozenset({"--unset", "--chdir", "--argv0"}),
            long_optional=frozenset({"--block-signal", "--default-signal", "--ignore-signal"}),
        ),
        assignments=True,
    ),
    # nice also reads the obsolete adjustment forms `-N` and `-+N`, so digits and `+` are flags.
    "nice": PrefixWrapper(
        Options(short_flags="0123456789+", short_values="n", long_values=frozenset({"--adjustment"}))
    ),
    "ionice": PrefixWrapper(
        Options(
            short_flags="tVh",
            short_values="cnpPu",
            long_flags=frozenset({"--ignore"}),
            long_values=frozenset({"--class", "--classdata", "--pid", "--pgid", "--uid"}),
        )
    ),
    "timeout": PrefixWrapper(
        Options(
            short_flags="fpv",
            short_values="ks",
            long_flags=frozenset({"--foreground", "--preserve-status", "--verbose"}),
            long_values=frozenset({"--kill-after", "--signal"}),
        ),
        operands=1,
    ),
    "stdbuf": PrefixWrapper(Options(short_values="ioe", long_values=frozenset({"--input", "--output", "--error"}))),
    "time": PrefixWrapper(
        Options(
            short_flags="apqvV",
            short_values="fo",
            long_flags=frozenset({"--append", "--portability", "--quiet", "--verbose"}),
            long_values=frozenset({"--format", "--output"}),
        )
    ),
    "command": PrefixWrapper(Options(short_flags="pvV"), listing=frozenset({"-v", "-V"})),
    "exec": PrefixWrapper(Options(short_flags="cl", short_values="a")),
    "builtin": PrefixWrapper(),
    "xargs": PrefixWrapper(
        Options(
            short_flags="0oprtx",
            short_values="adEILnPs",
            short_optional="eil",
            long_flags=frozenset({
                "--null",
                "--open-tty",
                "--interactive",
                "--no-run-if-empty",
                "--verbose",
                "--exit",
                "--show-limits",
            }),
            long_values=frozenset({
                "--arg-file",
                "--delimiter",
                "--max-args",
                "--max-procs",
                "--max-chars",
                "--process-slot-var",
            }),
            long_optional=frozenset({"--eof", "--replace", "--max-lines"}),
        )
    ),
    "sudo": PrefixWrapper(
        Options(
            short_flags="ABbEeHiKklNnPSsVv",
            short_values="aCcDgpRrTtUu",
            short_optional="h",
            long_flags=frozenset({
                "--askpass",
                "--background",
                "--bell",
                "--edit",
                "--set-home",
                "--login",
                "--remove-timestamp",
                "--reset-timestamp",
                "--list",
                "--no-update",
                "--non-interactive",
                "--preserve-groups",
                "--stdin",
                "--shell",
                "--validate",
            }),
            long_values=frozenset({
                "--auth-type",
                "--close-from",
                "--login-class",
                "--chdir",
                "--group",
                "--host",
                "--prompt",
                "--chroot",
                "--role",
                "--type",
                "--command-timeout",
                "--other-user",
                "--user",
            }),
            long_optional=frozenset({"--preserve-env"}),
        ),
        assignments=True,
        shell_options=frozenset({"-s", "-i", "--shell", "--login"}),
    ),
    "doas": PrefixWrapper(Options(short_flags="Lns", short_values="Cu"), shell_options=frozenset({"-s"})),
    "chroot": PrefixWrapper(
        Options(long_flags=frozenset({"--skip-chdir"}), long_values=frozenset({"--groups", "--userspec"})),
        operands=1,
        shell_by_default=True,
    ),
    "flock": FlockWrapper(
        Options(
            short_flags="sexnoFuhV",
            short_values="wE",
            long_flags=frozenset({
                "--shared",
                "--exclusive",
                "--unlock",
                "--nonblock",
                "--nb",
                "--close",
                "--no-fork",
                "--verbose",
            }),
            long_values=frozenset({"--timeout", "--wait", "--conflict-exit-code"}),
        ),
        operands=1,
    ),
    "unbuffer": PrefixWrapper(Options(short_flags="p")),
    "script": ScriptWrapper(
        Options(
            short_flags="aefqhV",
            short_values="BcEIOoTm",
            short_optional="t",
            long_flags=frozenset({"--append", "--return", "--flush", "--force", "--quiet"}),
            long_values=frozenset({
                "--command",
                "--echo",
                "--log-in",
                "--log-out",
                "--log-io",
                "--log-timing",
                "--logging-format",
                "--output-limit",
            }),
            long_optional=frozenset({"--timing"}),
        )
    ),
    "eval": EvalWrapper(),
    "trap": TrapWrapper(Options(short_flags="lpP")),
    "alias": AliasWrapper(Options(short_flags="p")),
    "source": SourceWrapper(),
    ".": SourceWrapper(),
    "bash": _SHELL,
    "sh": _SHELL,
    "dash": _SHELL,
    "zsh": _SHELL,
    "ksh": _SHELL,
}
