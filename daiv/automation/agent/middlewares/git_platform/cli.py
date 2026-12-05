from __future__ import annotations

import asyncio
import logging
import os
import shlex
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from automation.agent.middlewares.file_system import write_tool_result_to_file
from automation.agent.utils import repo_relative_text

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping

    from deepagents.backends.protocol import BackendProtocol
    from langchain.tools import ToolRuntime

    from automation.agent.context import RuntimeCtx


logger = logging.getLogger("daiv.tools")


DEFAULT_CLI_TIMEOUT = 30

type AllowCommands = dict[str, set[str] | Literal["*"]]


@dataclass(frozen=True)
class PlatformCli:
    """One platform's CLI as :func:`check_subcommand` and :func:`run_cli` see it: how its errors read and what its
    policy allows.

    ``check_arguments`` gets an allowed command's resource, action and remaining arguments, and returns those
    arguments as the CLI is to be given them, or an ``error: ...``.
    """

    display_name: str
    tool_name: str
    executable: str
    usage: str
    example: str
    allow_commands: AllowCommands
    check_arguments: Callable[[str, str, list[str]], list[str] | str]


@dataclass(frozen=True)
class Flag:
    """A flag an allowed command takes: the spelling the CLI is given, whether it takes a value, and a check on that
    value that returns an ``error: ...`` or ``None``."""

    name: str
    takes_value: bool
    check: Callable[[str], str | None] | None = None


type FlagTable = Mapping[str, Flag]
"""Every spelling of every flag one command takes, so ``--body`` and ``-b`` can name the same :class:`Flag`."""


@dataclass(frozen=True)
class ParsedArgs:
    flags: list[tuple[Flag, str | None]]
    positionals: list[str]

    def canonical_flags(self) -> list[str]:
        """The flags as ``--name=value``, a form no CLI parser can read as another flag."""
        return [flag.name if value is None else f"{flag.name}={value}" for flag, value in self.flags]


@dataclass(frozen=True)
class CliInvocation:
    """How to run one checked subcommand: the arguments after the executable, the platform's environment, and what
    to do to a successful output before the model reads it."""

    args: list[str]
    env: dict[str, str]
    postprocess: Callable[[str], str] | None = None


_PUBLISHED_TEXT_FLAGS = frozenset({
    "--body",
    "--title",
    "--description",
    "--notes",
    "--note",
    "--message",
    "--content",
    "-b",
    "-t",
    "-n",
})


def _repo_relative_flag_values(args: list[str]) -> list[str]:
    """``args`` with the values of the flags that carry published text made repo-relative.

    Handles ``--flag value`` and ``--flag=value``. Every other argument, file and position flags included,
    is passed through unchanged.
    """
    rewritten: list[str] = []
    value_follows = False
    for arg in args:
        if value_follows:
            rewritten.append(repo_relative_text(arg))
            value_follows = False
            continue
        flag, sep, value = arg.partition("=")
        if sep and flag in _PUBLISHED_TEXT_FLAGS:
            rewritten.append(f"{flag}={repo_relative_text(value)}")
        else:
            rewritten.append(arg)
            value_follows = arg in _PUBLISHED_TEXT_FLAGS
    return rewritten


def _is_allowed_cli_command(resource: str, action: str, allow_commands: AllowCommands) -> tuple[bool, str]:
    allowed_actions = allow_commands.get(resource)
    if allowed_actions is None:
        logger.warning("[git-platform] The subcommand '%s' is not allowed by policy.", resource)
        return False, f"error: The subcommand '{resource}' is not allowed by policy."

    if allowed_actions == "*":
        return True, ""

    if action in allowed_actions:
        return True, ""

    logger.warning("[git-platform] The action '%s' for subcommand '%s' is not allowed by policy.", action, resource)
    return False, f"error: The action '{action}' for subcommand '{resource}' is not allowed by policy."


def _cli_failure_message(platform: str, returncode: int, stdout: bytes, stderr: bytes) -> str:
    """Report a failed CLI call with its stdout too: some commands exit non-zero with the answer on stdout
    (``gh pr checks`` exits 1 when a check failed and prints the checks table)."""
    message = f"error: {platform} command failed (exit code {returncode}). Details: {stderr.decode('utf-8').strip()}"
    if output := stdout.decode("utf-8").strip():
        message += f"\nOutput:\n{output}"
    return message


def check_subcommand(cli: PlatformCli, subcommand: str) -> list[str] | str:
    """Parse ``subcommand`` and check it against ``cli``'s policy: the arguments, or an ``error: ...`` to return."""
    if not subcommand or not subcommand.strip():
        return f"error: Subcommand cannot be empty. Format: '{cli.usage}'"

    try:
        args = _repo_relative_flag_values(shlex.split(subcommand.strip()))
    except ValueError as e:
        return f"error: Failed to parse subcommand: {e}. Check for unmatched quotes."

    incomplete = f"error: Incomplete subcommand. Expected format: '{cli.usage}'. Got: '{subcommand}'"
    if len(args) < 2:
        return incomplete

    resource, action = args[0:2]

    if resource == cli.executable:
        return (
            f"error: Do not include '{cli.executable}' command prefix. "
            f"Start directly with the object. Example: '{cli.example}'"
        )

    if not action:
        return incomplete

    is_allowed, policy_message = _is_allowed_cli_command(resource, action, cli.allow_commands)
    if not is_allowed:
        return policy_message

    checked = cli.check_arguments(resource, action, args[2:])
    if isinstance(checked, str):
        return checked

    return [resource, action, *checked]


def parse_flags(
    args: list[str], table: FlagTable, command: str, *, switch_values: Collection[str] = ("true", "false")
) -> ParsedArgs | str:
    """Read ``args`` as pflag does, admitting only the flags in ``table``: the flags with their values, and the
    positionals, or an ``error: ...``.

    A flag that takes a value takes the next argument whatever it looks like, unless the value is attached
    (``--body=x``, ``-bx``, ``-b=x``). Short switches combine (``-ab``), and everything after ``--`` is positional.
    A switch takes an attached value only from ``switch_values``: pass none for a CLI whose switches take no value.
    """
    flags: list[tuple[Flag, str | None]] = []
    positionals: list[str] = []
    rest = iter(args)
    for arg in rest:
        if arg == "--":
            positionals.extend(rest)
        elif arg.startswith("--"):
            name, sep, attached = arg.partition("=")
            if (flag := table.get(name)) is None:
                return _flag_not_allowed(name, table, command)
            value = attached if sep else (next(rest, None) if flag.takes_value else None)
            if error := _check_flag_value(flag, name, value, switch_values):
                return error
            flags.append((flag, value))
        elif arg.startswith("-") and len(arg) > 1:
            shorthands = arg[1:]
            while shorthands:
                name, shorthands = f"-{shorthands[0]}", shorthands[1:]
                if (flag := table.get(name)) is None:
                    return _flag_not_allowed(name, table, command)
                value = None
                if shorthands.startswith("=") or (shorthands and flag.takes_value):
                    value, shorthands = shorthands.removeprefix("="), ""
                elif flag.takes_value:
                    value = next(rest, None)
                if error := _check_flag_value(flag, name, value, switch_values):
                    return error
                flags.append((flag, value))
        else:
            positionals.append(arg)
    return ParsedArgs(flags=flags, positionals=positionals)


def _check_flag_value(flag: Flag, name: str, value: str | None, switch_values: Collection[str]) -> str | None:
    if not flag.takes_value:
        if value is not None and value not in switch_values:
            return f"error: '{name}' takes no value, got '{value}'."
        return None
    if value is None:
        return f"error: '{name}' needs a value."
    return flag.check(value) if flag.check else None


def _flag_not_allowed(name: str, table: FlagTable, command: str) -> str:
    logger.warning("[git-platform] The flag '%s' for '%s' is not allowed by policy.", name, command)
    allowed = ", ".join(sorted({flag.name for flag in table.values()}))
    return f"error: The flag '{name}' is not allowed for '{command}'. Allowed flags: {allowed}."


async def run_cli(
    cli: PlatformCli,
    invocation: CliInvocation,
    runtime: ToolRuntime[RuntimeCtx],
    *,
    to_file: bool,
    backend: BackendProtocol,
) -> str:
    """Run ``invocation`` as a subprocess, without shell expansion, and return what the model reads back.

    With ``to_file`` the full result is written to the large-tool-results dir through ``backend`` and a compact
    confirmation comes back; otherwise the output comes back inline, and the filesystem middleware evicts it to that
    same dir when it is too large.
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),  # noqa: S108
        **invocation.env,
    }

    try:
        process = await asyncio.create_subprocess_exec(
            cli.executable, *invocation.args, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )

        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=DEFAULT_CLI_TIMEOUT)
    except TimeoutError:
        try:
            process.kill()
            await process.wait()
        except Exception as e:
            logger.warning("[%s] Failed to kill %s process: %s", cli.tool_name, cli.display_name, e)
        return (
            f"error: {cli.display_name} command timed out after {DEFAULT_CLI_TIMEOUT} seconds. "
            "The operation may be too complex or the API is slow."
        )
    except Exception as e:
        logger.exception("[%s] Failed to execute %s command.", cli.tool_name, cli.display_name)
        return f"error: Failed to execute {cli.display_name} command. Details: {e}"

    if process.returncode != 0:
        return _cli_failure_message(cli.display_name, process.returncode, stdout, stderr)

    output = stdout.decode("utf-8").strip()
    if not output:
        # Failures returned above, so "no file was written" means a genuinely empty result, not a failed command.
        empty = "(empty result — command succeeded with no output, e.g. an empty list or no matches)"
        if to_file:
            empty += "\n(note: no file was written — the command produced no output.)"
        return empty

    if invocation.postprocess:
        output = invocation.postprocess(output)

    if to_file:
        return await write_tool_result_to_file(output, runtime=runtime, backend=backend, tool_name=cli.tool_name)
    return output
