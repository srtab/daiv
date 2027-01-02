from __future__ import annotations

import json
import logging
from enum import Enum
from typing import TYPE_CHECKING, Annotated, Any, NotRequired

import httpx
from langchain.agents.middleware import AgentMiddleware, AgentState, ModelRequest, ModelResponse
from langchain.agents.middleware.types import OmitFromOutput
from langchain.tools import ToolRuntime  # noqa: TC002
from langchain_core.tools import BaseTool, tool
from langgraph.typing import StateT  # noqa: TC002
from plugins.conf import settings as plugins_settings

from automation.agent.context import RuntimeCtx  # noqa: TC001
from automation.agent.sent_prompt import Fact
from automation.agent.workspace.bash_policy.command_parser import CommandParseError, parse_command
from automation.agent.workspace.bash_policy.command_policy import (
    CommandPolicy,
    DenialReason,
    evaluate_command_policy,
    parse_rule,
)
from core.conf import settings
from core.constants import SANDBOX_TIMEOUT_EXIT_CODE
from core.sandbox.client import is_transient_sandbox_error
from core.site_settings import site_settings

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langgraph.runtime import Runtime

    from automation.agent.workspace.base import Workspace
    from automation.agent.workspace.sandbox_backend import SandboxFileBackend
    from automation.agent.workspace.session import SandboxSession
    from core.sandbox.schemas import RunCommandResult, RunCommandsResponse


logger = logging.getLogger("daiv.tools")

BASH_TOOL_NAME = "bash"

BASH_DEFAULT_TIMEOUT = 300

BASH_TOOL_DESCRIPTION = """\
Executes a bash command in a fresh shell.

Session behavior:
- Environment does NOT persist: each invocation runs in a fresh shell, so a variable you `export` is gone in the next one. Set what a command needs in the same invocation (`FOO=1 make test`).
- Working directory does NOT persist: each invocation starts in the repository root `/workspace/repo` (PWD resets). You may also read/write elsewhere under `/workspace` (e.g. the `/workspace/tmp` scratchpad) using absolute paths.

**CRITICAL (PWD resets):** Do NOT rely on `cd`. Maintain context using absolute paths.
  <good-example>pytest /workspace/repo/tests</good-example>
  <bad-example>cd /workspace/repo/tests && pytest</bad-example>

Result format:
- On success, returns a JSON object `{{"commands": [...]}}`.
  - `commands` is a list of per-command result objects including at least `command`, `output`, and `exit_code`.
- You MUST inspect each command's `exit_code` and treat non-zero values or tracebacks in `output` as failures, not as successful verification.
- On infrastructure failure, the tool may return a plain string starting with `error:` instead of JSON. Treat that as a tool failure, not as a test result.

Intended use:
- Terminal operations: running tests, builds, linters/formatters, package managers, and git inspection.
{docker_use}

Do NOT use bash for file operations when dedicated tools exist:
- File listing: use `ls` tool (not shell ls)
- File search: use `glob` (not find)
- Content search: use the dedicated `grep` tool — it takes a regex (not shell grep/rg)
- Read files: use `read_file` (not cat/head/tail)
- Edit files: use `edit_file` (not sed/awk)
- Write files: use `write_file` (not echo/heredocs)
- The file tools only reach the workspace: for a file outside it (e.g. an installed package, or a path they reject as out-of-workspace), bash is the right tool.

Do NOT use bash to bypass dedicated tools:
- Do not invoke `gitlab`, `gh`, `python -m gitlab`, `gh api`, or direct platform API calls from bash.
- Do not use bash, Python subprocesses or `curl` as a fallback when a dedicated tool (for example `gitlab`, `gh`, `web_search` or `web_fetch`) rejects an action due to validation, permissions, unsupported scope, or policy: use another dedicated tool, or stop and explain the limitation.

Before executing commands that create new files/directories:
1) Verify the parent directory with the `ls` tool (to ensure the target location is correct).
2) Then run the command.

Command rules:
- Quote paths with spaces using double quotes.
- Prefer single-purpose commands.
- For dependent steps that must run in one invocation, chain with `&&`.
- Use `;` only when later steps should run even if earlier ones fail.
- Avoid interactive commands.
- A dev server, watcher or other process that does not exit on its own holds the call until it times out. Start it detached instead: `setsid nohup <cmd> > <log> 2>&1 < /dev/null &`, with `<log>` under `/workspace/tmp`. `<cmd>` is a program and its arguments, so environment variables go before `setsid`; when the process needs its own directory, a `cd <dir> &&` goes before them too, the one exception to avoiding `cd` (`cd /workspace/repo/web && PORT=3000 setsid nohup npm run dev > /workspace/tmp/dev.log 2>&1 < /dev/null &`). Read `<log>` before you rely on the process. Run every other command in the foreground.
- Do not use newlines to separate commands (newlines are OK inside quoted strings).

Safety boundaries:
- Writes must stay strictly within the workspace; do not touch parent directories or $HOME, and do not follow symlinks that exit the workspace.
- Avoid high-impact or system-level actions.
- No DB schema changes/migrations/seeds.
{docker_boundary}
"""  # noqa: E501


def _bash_timeout_limits() -> tuple[int, int]:
    """The default and maximum per-command timeout; the maximum is the site's ``sandbox_timeout``."""
    maximum = max(1, int(site_settings.sandbox_timeout))
    return min(BASH_DEFAULT_TIMEOUT, maximum), maximum


def _command_timeout(requested: int | None, default: int, maximum: int) -> int:
    """The timeout to run a command with: 0 or less asks for no limit, so it gets the maximum."""
    if requested is None:
        return default
    return min(requested, maximum) if requested > 0 else maximum


def _bash_tool_description(default_timeout: int, max_timeout: int, *, docker: bool) -> str:
    if docker:
        docker_use = (
            "- Docker: this sandbox has its own engine, so you may build images and run containers when the task or "
            "its verification needs them (see the Docker section of the system prompt)."
        )
        docker_boundary = "- Never push a Docker image."
    else:
        docker_use = (
            "- Docker is often unavailable; do not use it unless explicitly requested by the user (and never "
            "build/push/run containers or images)."
        )
        docker_boundary = "- No Docker image/container build/push/run actions."
    description = BASH_TOOL_DESCRIPTION.format(docker_use=docker_use, docker_boundary=docker_boundary)
    return (
        f"{description}\n"
        "Timeouts:\n"
        f"- A command times out after {default_timeout} seconds. Pass `timeout` (in seconds, at most {max_timeout}) "
        "for a command you expect to take longer, such as a full test suite or a build. A larger `timeout`, or 0, "
        "gets the maximum.\n"
        f"- A timed-out command returns exit code {SANDBOX_TIMEOUT_EXIT_CODE}.\n"
    )


def _explain_sandbox_timeout(result: RunCommandResult, timeout: int, max_timeout: int) -> RunCommandResult:
    """Tell the agent what to do about a command the sandbox timed out.

    Exit 124 from the command itself (``timeout 5 make``) is left untouched.
    """
    if not result.timed_out:
        return result
    if timeout < max_timeout:
        next_step = f"If it needs longer, run it again with a larger `timeout` (at most {max_timeout} seconds)"
    else:
        next_step = f"{max_timeout} seconds is the maximum `timeout`, so narrow the command down"
    advice = f"{next_step}; for a test suite, run a subset of the tests instead."
    return result.model_copy(update={"output": f"{result.output}\n{advice}"})


_NO_NETWORK = (
    "The sandbox has no general network access: package installs and downloads fail, so verify with what is "
    "already installed."
)
_NO_DOCKER = "The sandbox has no Docker engine: Docker commands fail, so verify without containers."


def _docker_section(*, networked: bool) -> str:
    network = (
        "- Pulls, builds and containers reach only the hosts the sandbox may reach. A pull that is refused because "
        "of the network policy keeps failing: say so instead of retrying.\n"
        "- Containers and build steps already trust the certificate authority of the sandbox's network proxy, so add "
        "no certificate to a command, an image or a Dockerfile. HTTPS still fails certificate checks in clients with "
        "built-in roots or pinned certificates, and in the steps of a builder from `docker buildx create`.\n"
        if networked
        else "- The sandbox has no general network access, so no image can be pulled: only images already in the "
        "engine, or built from them, are usable.\n"
    )
    return f"""\
## Docker

This sandbox has a Docker engine of its own. Use it through `{BASH_TOOL_NAME}` when the work needs containers, such as a database the tests expect or a Dockerfile you changed.

- The image provides the `docker` CLI, and its Compose plugin only if it was installed. When `docker` is missing, say so and go on without it.
- The first Docker command waits about 10 seconds for the engine to start.
- Bind mounts work only from paths under `/workspace`; the engine sees no other path of the sandbox.
- Containers run as root unless told otherwise, and you cannot edit or delete the files root writes to a bind mount. When a container writes to one, run it as your user: `docker run --user "$(id -u):$(id -g)"`, or `user:` in Compose.
- Published TCP ports open on the sandbox's `localhost` (`-p 5432:5432` is reached at `localhost:5432`). UDP ports and the ports of `--network host` containers do not.
{network}- Start long-running containers with `docker run -d`. A command that times out leaves the containers it started running, so stop them yourself, and remove the ones you no longer need.

"""  # noqa: E501


def sandbox_system_prompt(*, networked: bool, docker: bool = False) -> str:
    """The bash, Docker and scratchpad sections of the system prompt; *networked* is the run's sandbox network setting,
    and *docker* whether its sandbox has a Docker engine."""
    network = "" if networked else f"- {_NO_NETWORK}\n"
    docker_section = _docker_section(networked=networked) if docker else ""
    return f"""\
## Bash tool

You can use `{BASH_TOOL_NAME}` to execute shell commands in the workspace for verification and tooling (tests/builds/linters/package managers) and for git INSPECTION (status/diff/log/show).

Decision rules:
- If you can verify something quickly by running a command, do so instead of guessing.
- Prefer small, targeted commands; avoid “decorative” command output or extra commands used only for formatting.
- When the project's test or dev dependencies are missing, install them all in one batch with the ecosystem's standard bulk install command, from its manifest or lockfile (e.g., setup.py, pyproject.toml, package.json, Cargo.toml, go.mod, environment.yml), not one ImportError at a time. Install individual packages only as a fallback.

Infrastructure failure policy:
- The bash tool reports infrastructure problems (not command results) as a string starting with `error:`. Read it: some say the problem is temporary and invite a single retry of the same command; others say the tool is unavailable for the rest of the conversation. Follow the instruction the error gives you.
- Stop invoking `{BASH_TOOL_NAME}` once an error says the tool is unavailable, OR once the same `error:` string occurs on two consecutive commands. After that, switch to static reasoning only (code reading/search) and clearly mention that you cannot run commands.

Environment awareness:
- The sandbox is a minimal container. Common tools (test runners, package managers, linters) may not be installed.
{network}
Git repository layout:
- Only the source branch is checked out locally; target branches (e.g., `main`) exist as remote-tracking refs only. Use `origin/<branch>` for any target — `git diff origin/main...HEAD`, not `git diff main...HEAD`. The bare-name form fails with `fatal: ambiguous argument`.
- Run `git branch -a` if you need to confirm what refs are available.

Git: use it only to inspect (status/diff/log/show), and to merge a branch in when asked, as the Git context section describes. Never commit, push, cherry-pick, rebase, reset, stash, switch branches (`git switch`, `git checkout`), change git config or discard all working-tree changes, even if the user asks. Restore a single file with `git restore <path>`.

{docker_section}## Scratchpad (`/workspace/tmp`)
`/workspace/tmp` is an ephemeral per-run scratchpad shared between your file tools and bash. Use it for temporary scripts, generated data, fetched inputs, and intermediate step outputs. Files under `/workspace/tmp` are NEVER committed and are discarded when the run ends. Anything that must reach the merge/pull request must be written under the repository working directory (`/workspace/repo`) instead, never `/workspace/tmp`."""  # noqa: E501


_BRANCH_SWITCH_HINT = (
    " Switching branches is unavailable: the Git middleware pushes to the branch the run started on. "
    "To restore files, use `git restore <path>` (with `--source=<ref>`, `--ours` or `--theirs` as needed)."
)
_RULE_HINTS = {
    "git merge": (
        " Start the merge with exactly `git merge --no-commit --no-ff <ref>`, or undo one with `git merge --abort`. "
        "Do not commit it yourself (`--continue` included): the Git middleware commits it at turn-end "
        "(see the Git context section in the system prompt)."
    ),
    "git checkout": _BRANCH_SWITCH_HINT,
    "git switch": _BRANCH_SWITCH_HINT,
}


def _check_command_policy(command: str, runtime: ToolRuntime[RuntimeCtx]) -> str | None:
    """
    Parse *command* with Parable and evaluate it against the effective policy.

    Returns an ``error:`` string if the command is denied, or ``None`` if it may
    proceed to sandbox execution.

    Failure mode: if parsing fails, the command is rejected (fail-closed).
    """
    tool_call_id = getattr(runtime, "tool_call_id", None)

    policy = CommandPolicy(
        disallow=[parse_rule(r) for r in settings.SANDBOX_COMMAND_POLICY_DISALLOW],
        allow=[parse_rule(r) for r in settings.SANDBOX_COMMAND_POLICY_ALLOW],
    )

    # Parse the command string.
    try:
        segments = parse_command(command)
    except CommandParseError as exc:
        logger.warning(
            "[%s] bash_policy_parse_failed: command could not be parsed (id=%s, reason=%r)",
            BASH_TOOL_NAME,
            tool_call_id,
            exc.reason,
            extra={
                "event": "bash_policy_parse_failed",
                "reason_category": DenialReason.PARSE_FAILURE,
                "tool_call_id": tool_call_id,
            },
        )
        return (
            f"error: Command blocked — could not parse command safely (reason: {exc.reason}). "
            "Verify that the command is well-formed and retry."
        )

    # Evaluate policy.
    result = evaluate_command_policy(segments, policy)
    if result.allowed:
        return None

    # Sanitize log fields to prevent injection of newlines/control characters
    sanitized_rule = (result.matched_rule or "").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    sanitized_segment = (result.denied_segment or "").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")

    logger.warning(
        "[%s] bash_policy_denied: command denied (id=%s, reason=%s, rule=%r, segment=%r)",
        BASH_TOOL_NAME,
        tool_call_id,
        result.denial_reason,
        sanitized_rule,
        sanitized_segment,
        extra={
            "event": "bash_policy_denied",
            "reason_category": result.denial_reason,
            "matched_rule": sanitized_rule,
            "denied_segment": sanitized_segment,
            "tool_call_id": tool_call_id,
        },
    )

    reason_label = result.denial_reason.value if result.denial_reason else "policy"
    matched = result.matched_rule or "unknown"
    hint = _RULE_HINTS.get(matched)
    if hint is None:
        hint = " This capability is intentionally unavailable — do not rephrase or try synonyms."
        if matched.startswith("git "):
            hint += (
                " The Git middleware commits and pushes file changes automatically at turn-end "
                "(see the Git context section in the system prompt)."
            )
    return (
        f"error: Command blocked by policy ({reason_label}): "
        f"the command or one of its sub-commands matches the rule '{matched}'.{hint}"
    )


class BashFailure(Enum):
    """Why a bash invocation produced no result, mapped to the guidance the agent gets.

    The agent only knows what the tool message and system prompt tell it — it has no view of
    transport details — so the failure is classified here into one of two actionable buckets:

    - ``TRANSIENT``: a momentary transport/server hiccup (no HTTP response, or a retryable status
      like a timeout/rate-limit/5xx). A retry may succeed.
    - ``PERMANENT``: the sandbox rejected the call in a way a retry will not fix (auth, session
      gone, malformed request). The bash tool is unusable for the rest of the run.
    """

    TRANSIENT = "transient"
    PERMANENT = "permanent"


# Agent-facing guidance for a bash call that returned no result. Both deliberately start with
# `error:` so the agent treats them as infrastructure failures, not command output (per the tool
# description and system prompt). The TRANSIENT text is kept byte-stable (no status codes, no
# per-call detail) so the system prompt's "two identical `error:` strings ⇒ stop" backstop still
# fires when a retry fails the same way.
_BASH_TRANSIENT_ERROR = (
    "error: The sandbox did not return a result for this command — a temporary problem reaching it "
    "interrupted the call, so the command may or may not have run. This is usually transient. "
    "You may retry this exact command ONCE. If the retry returns this same error, stop using the "
    "bash tool for the rest of this conversation and tell the user you were unable to run commands."
)

_BASH_PERMANENT_ERROR = (
    "error: The bash tool is unavailable for the rest of this conversation. The sandbox rejected "
    "the call in a way that will not recover by retrying, and no command was executed. Do NOT call "
    "the bash tool again — further calls will fail the same way."
)

_BASH_FAILURE_MESSAGES = {BashFailure.TRANSIENT: _BASH_TRANSIENT_ERROR, BashFailure.PERMANENT: _BASH_PERMANENT_ERROR}


async def _run_bash_commands(
    backend: SandboxFileBackend, commands: list[str], *, timeout: int
) -> RunCommandsResponse | BashFailure:
    """Run bash commands through the run's bound :class:`SandboxFileBackend`.

    On success returns the :class:`RunCommandsResponse`. Degrades only ``httpx`` transport/HTTP
    errors to a :class:`BashFailure` (classified transient vs. permanent) so the bash tool can hand
    the agent self-contained guidance — retry once vs. stop using the tool — instead of crashing the
    run. Other failures are intentionally NOT caught and propagate: a malformed or schema-mismatched
    200 body (``json.JSONDecodeError`` / ``pydantic.ValidationError``) and an unbound-backend
    ``RuntimeError`` are wire/programming bugs that should fail loud rather than masquerade as a soft
    sandbox failure.
    """
    try:
        return await backend.run_commands(commands, fail_fast=True, timeout=timeout)
    except httpx.RequestError:
        # No HTTP response at all (timeout, connection refused, network blip): the sandbox is
        # momentarily unreachable, so a retry may connect — transient.
        logger.exception("Transport error calling sandbox API; treating as transient.")
        return BashFailure.TRANSIENT
    except httpx.HTTPStatusError as e:
        if is_transient_sandbox_error(e):
            logger.warning("Transient sandbox error %s: %s", e.response.status_code, e.response.text)
            return BashFailure.TRANSIENT
        logger.exception("Status code %s calling sandbox API: %s", e.response.status_code, e.response.text)
        return BashFailure.PERMANENT


class SandboxState(AgentState):
    """
    Schema for the sandbox state.
    """

    session_id: NotRequired[Annotated[str | None, OmitFromOutput]]
    """
    The sandbox session ID.
    """
    sandbox_fingerprint: NotRequired[Annotated[str | None, OmitFromOutput]]
    """``SandboxSpec.fingerprint`` of the run that last acquired ``session_id``; ``None`` (an older checkpoint) skips
    the environment-change check."""
    sandbox_person: NotRequired[Annotated[str | None, OmitFromOutput]]
    """``SandboxSession.person`` of that run; ``None`` (an older checkpoint) counts as another person."""
    sandbox_hook_plugins: NotRequired[Annotated[list[int] | None, OmitFromOutput]]
    """The ids of the plugins whose hooks may have run in ``session_id``; ``None`` (an older checkpoint) is none."""


class SandboxMiddleware(AgentMiddleware):
    """
    Middleware that gives the agent its run's sandbox: the ``bash`` tool, the sandbox system prompt, and the record of
    the run's :class:`~automation.agent.workspace.session.SandboxSession` in the checkpoint. The agent's file tools
    (``read_file``/``write_file``/``edit_file``/``ls``/``glob``/``grep``) then operate on the sandbox through the
    ``/workspace`` :class:`SandboxFileBackend`; it is the one true store, with no local mirror to keep in sync.

    The session is the run executor's: it acquires it (:func:`~automation.agent.workspace.session.acquire_sandbox`)
    before building the agent, so the build can read the repository's subagents from the container, and releases it
    afterwards, whatever the agent did. A turn that skips the sandbox (``skips_sandbox``) acquires none. Subagents share
    the parent's session and record the same values.

    Args:
        workspace: The run's sandbox workspace; its ``bash`` backs the tool and its session is recorded here.

    Example:
        ```python
        from langchain.agents import create_agent

        agent = create_agent(
            model="openai:gpt-4o",
            middleware=[SandboxMiddleware(workspace=SandboxWorkspace(session))],
        )
        ```
    """

    state_schema = SandboxState

    def __init__(self, *, workspace: Workspace):
        if site_settings.sandbox_api_key is None:
            raise RuntimeError("Sandbox API key is not configured. Set DAIV_SANDBOX_API_KEY or use the config UI.")
        bash, session = workspace.bash, workspace.session
        if bash is None or session is None:
            raise ValueError("SandboxMiddleware needs a workspace with a shell and a sandbox session")
        self._bash: SandboxFileBackend = bash
        self._session: SandboxSession = session
        self._workspace = workspace
        self.tools = [self._build_bash_tool()]

    def _build_bash_tool(self) -> BaseTool:
        """Build a bash tool that runs commands through the workspace's shell."""

        default_timeout, max_timeout = _bash_timeout_limits()
        description = _bash_tool_description(default_timeout, max_timeout, docker=self._session.spec.docker)

        @tool(BASH_TOOL_NAME, description=description)
        async def bash_tool(
            command: Annotated[str, "The command to execute."],
            # Not `ToolRuntime[RuntimeCtx]`: pydantic would walk all of `RuntimeCtx` on every agent build.
            runtime: ToolRuntime,
            timeout: Annotated[
                int | None, "Seconds to let the command run; 0 means the maximum. Omit to use the default."
            ] = None,
        ) -> str:
            """Run a Bash command in a fresh shell in this run's sandbox."""
            denial_error = _check_command_policy(command, runtime)  # ty: ignore[invalid-argument-type]
            if denial_error:
                return denial_error

            limit = _command_timeout(timeout, default_timeout, max_timeout)
            result = await _run_bash_commands(self._bash, [command], timeout=limit)
            if isinstance(result, BashFailure):
                return _BASH_FAILURE_MESSAGES[result]

            # The sandbox is authoritative: bash mutations already live in /workspace/repo,
            # so there is no local repo to keep in sync here.
            results = [_explain_sandbox_timeout(r, limit, max_timeout) for r in result.results]
            return json.dumps({"commands": [r.model_dump(mode="json") for r in results]})

        return bash_tool

    def _hook_plugins(self) -> set[int]:
        """The run's plugins whose hooks may run in its container."""
        if not plugins_settings.HOOKS_ENABLED:
            return set()
        placed = self._workspace.plugins.placed
        return {plugin.plugin_id for plugin in placed if plugin.plugin_id is not None and plugin.manifest.hooks}

    async def abefore_agent(self, state: StateT, runtime: Runtime[RuntimeCtx]) -> dict[str, Any] | None:  # ty: ignore[incompatible-method-override]
        """Record the container the executor acquired in the checkpoint, for the next turn to reuse."""
        session = self._session
        session_id = session.session_id
        if session_id is None:
            return None
        session.mark_checkpointed()
        recorded = {
            "session_id": session_id,
            "sandbox_fingerprint": session.fingerprint,
            "sandbox_person": session.person,
            "sandbox_hook_plugins": sorted(session.hook_plugins | self._hook_plugins()),
        }
        if all((state.get(key) or None) == (value or None) for key, value in recorded.items()):  # ty: ignore[missing-attribute]
            return None
        return recorded

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        """
        Append the sandbox system prompt to the request.

        Args:
            request: The model request being processed.
            handler: The handler function to call with the modified request.

        Returns:
            The model response from the handler.
        """
        prompt = sandbox_system_prompt(networked=self._networked, docker=self._session.spec.docker)
        return await handler(request.override(system_prompt=request.system_prompt + "\n\n" + prompt))  # ty: ignore[unsupported-operator]

    async def prompt_facts(self, request: ModelRequest) -> list[Fact]:
        network = (
            "The sandbox has network access: package installs and downloads can work."
            if self._networked
            else _NO_NETWORK
        )
        docker = _docker_section(networked=self._networked).strip() if self._session.spec.docker else _NO_DOCKER
        return [
            Fact(key="sandbox_network", value=str(self._networked), statement=network),
            Fact(key="sandbox_docker", value=docker, statement=docker),
        ]

    @property
    def _networked(self) -> bool:
        return self._session.spec.egress is not None
