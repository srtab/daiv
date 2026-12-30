import logging
from functools import cache, partial
from typing import TYPE_CHECKING, Any

import yaml
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.subagents import CompiledSubAgent
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, TodoListMiddleware
from langchain_core.messages import AIMessage

# Runtime (not TYPE_CHECKING) imports: RunnableLambda inspects the signatures of the callables it
# wraps (`accepts_config` -> `inspect.signature`), which evaluates their annotations, so `Runnable`
# and `RunnableConfig` must resolve at runtime — see SubagentGuard.
from langchain_core.runnables import Runnable, RunnableConfig, RunnableLambda
from langgraph.errors import GraphRecursionError
from skills.constants import CODE_REVIEW_AGENTS_PATH

from automation.agent.configured_models import ConfiguredModels
from automation.agent.constants import (
    BUILTIN_SUBAGENT_NAMES,
    CODE_REVIEW_DETECTOR_NAMES,
    EXPLORE_NAME,
    GENERAL_PURPOSE_NAME,
)
from automation.agent.hooks.texts import HookTexts
from automation.agent.middlewares.deferred_tools import (
    deferred_tools_middleware,
    direct_mcp_tools,
    inline_tool_definitions_middleware,
)
from automation.agent.middlewares.file_system import (
    CUSTOM_TOOL_DESCRIPTIONS,
    READ_ONLY_FS_TOOLS,
    READ_ONLY_PERMISSIONS,
    WORKSPACE_FS_TOOLS,
    DAIVFilesystemMiddleware,
    filesystem_absolute_path_directive,
)
from automation.agent.middlewares.git_platform import GitPlatformMiddleware
from automation.agent.middlewares.logging import ToolCallLoggingMiddleware
from automation.agent.middlewares.loop_breaker import LoopBreakerMiddleware
from automation.agent.middlewares.model_fallback import LoggedModelFallbackMiddleware
from automation.agent.middlewares.plugin_hooks import ToolHooksMiddleware
from automation.agent.middlewares.prompt_cache import AnthropicPromptCachingMiddleware
from automation.agent.middlewares.sandbox import BASH_TOOL_NAME, SandboxMiddleware
from automation.agent.middlewares.step_budget import StepBudgetMiddleware
from automation.agent.middlewares.summarization import build_summarization_middleware
from automation.agent.middlewares.tool_args import ToolArgumentBoundsMiddleware
from automation.agent.middlewares.truncated_response import TruncatedResponseMiddleware
from automation.agent.middlewares.web_fetch import WebFetchMiddleware
from automation.agent.middlewares.web_search import WebSearchMiddleware
from automation.agent.plugin_agents import AgentTools
from automation.agent.prompts import WRITE_TODOS_SYSTEM_PROMPT
from automation.agent.provider_errors import is_model_call_error
from core.constants import FRONTMATTER_RE
from core.model_choice import EMPTY_CHOICE, ModelChoice, parse_model_choice

if TYPE_CHECKING:
    from collections.abc import Callable, Collection
    from pathlib import Path

    from deepagents.backends import BackendProtocol
    from langchain.chat_models import BaseChatModel
    from langchain_core.tools import BaseTool

    from automation.agent.context import RuntimeCtx
    from automation.agent.plugin_agents import AgentModels, PluginSubagent, PluginSubagents
    from automation.agent.workspace.base import Workspace

logger = logging.getLogger("daiv.agent")

DETECTOR_STEP_LIMIT = 200


GENERAL_PURPOSE_DESCRIPTION = "General-purpose agent for researching complex questions, searching for code, and executing multi-step tasks. When you are searching for a keyword or file and are not confident that you will find the right match in the first few tries use this agent to perform the search for you. This agent has access to all tools as the main agent."  # noqa: E501


def _general_purpose_system_prompt(working_directory: str) -> str:
    root = working_directory.rstrip("/") + "/"
    return f"""You are an agent for DAIV. Given the user's message, you should use the tools available to complete the task. Do exactly what has been asked. When you complete the task respond with a detailed writeup.

- Your working directory is {root}.
- If the task is ambiguous, do not guess: report the ambiguity in your writeup so the caller can resolve it.
- For file searches: Use `grep` or `glob` when you need to search broadly. Use `read_file` when you know the specific file path.
- NEVER proactively create documentation files (*.md) or README files. Only create documentation files if explicitly requested.
- CRITICAL: All file paths in your response MUST be absolute paths exactly as returned by the tools (e.g., {root}src/app/utils.py). Never strip prefixes or convert to relative paths — the caller uses your paths directly in tool calls.

{filesystem_absolute_path_directive(working_directory)}
"""  # noqa: E501


# ALWAYS_LOADED_TOOLS (graph.py) minus `skill`/`task` (subagents spawn neither). A deferred tool
# stays loaded for the rest of the subagent's session once loaded; a delegate discovers needs
# incrementally, so expect several tool_search calls across a session. DAIV-owned tool names
# reference their canonical constant; deepagents-provided names (filesystem, write_todos) stay as
# literals.
SUBAGENT_ALWAYS_LOADED_TOOLS = frozenset({
    "ls",
    "read_file",
    "write_file",
    "edit_file",
    "glob",
    "grep",
    BASH_TOOL_NAME,
    "write_todos",
})


def _shared_subagent_middleware(
    model: BaseChatModel,
    backend: BackendProtocol,
    fallback_models: list[BaseChatModel] | None = None,
    *,
    hook_texts: HookTexts | None = None,
    step_budget: StepBudgetMiddleware | None = None,
) -> list[AgentMiddleware[Any, Any, Any]]:
    """The middleware every subagent stack shares.

    Context summarization, loop-break detection, model fallback (when ``fallback_models`` is
    given), ``step_budget`` (when given), tool-call logging, tool-call patching, tool-argument bounds, and the
    cut-off reply retry, in that order. The retry comes after the budget so that it is sent with the budget's
    reminder, and without tools on the last turn. Each stack adds
    ``AnthropicPromptCachingMiddleware`` after these, so the fallback wraps it and caching re-runs for
    each attempt's model, and after every middleware that rewrites the system prompt or the tools,
    which would drop the cache breakpoints it tags them with. ``ToolHooksMiddleware`` goes right before it, so that a
    plugin's hook sees the arguments that will run.
    """
    return [
        build_summarization_middleware(model, backend, hook_texts),
        LoopBreakerMiddleware(terminal="error"),
        *([LoggedModelFallbackMiddleware(*fallback_models)] if fallback_models else []),
        *([step_budget] if step_budget else []),
        ToolCallLoggingMiddleware(),
        PatchToolCallsMiddleware(),
        ToolArgumentBoundsMiddleware(),
        TruncatedResponseMiddleware(terminal="error"),
    ]


def _build_general_purpose_middleware(
    model: BaseChatModel,
    workspace: Workspace,
    runtime: RuntimeCtx,
    web_search_enabled: bool,
    web_fetch_enabled: bool,
    fallback_models: list[BaseChatModel] | None = None,
    mcp_tools: list[BaseTool] | None = None,
    *,
    hook_texts: HookTexts | None = None,
    defers_tools: bool = True,
) -> list:
    """
    Build the middleware stack for a general-purpose subagent.

    The subagent's ``SandboxMiddleware`` shares the parent's workspace, whose session the run executor acquired.

    ``mcp_tools`` is the parent agent's MCP toolset; when deferral is enabled it is exposed to the
    subagent via a ``DeferredToolsMiddleware`` (otherwise bound directly by the caller). This lets a
    ``task`` delegation actually call MCP tools instead of failing with ``command not found``.
    ``defers_tools`` off binds every tool, whatever the setting: the caller then binds ``mcp_tools`` itself.
    """
    bash_tool_enabled = workspace.bash is not None
    middleware: list[AgentMiddleware[Any, Any, Any]] = [
        TodoListMiddleware(system_prompt=WRITE_TODOS_SYSTEM_PROMPT),
        DAIVFilesystemMiddleware(
            backend=workspace.backend,
            custom_tool_descriptions=CUSTOM_TOOL_DESCRIPTIONS,
            tools=WORKSPACE_FS_TOOLS,
            skill_text=workspace.skills.text,
            hook_texts=hook_texts,
            _permissions=workspace.fs_permissions,
        ),
        GitPlatformMiddleware(git_platform=runtime.git_platform, backend=workspace.backend),
        *_shared_subagent_middleware(model, workspace.backend, fallback_models, hook_texts=hook_texts),
    ]

    if web_search_enabled:
        middleware.append(WebSearchMiddleware())

    if web_fetch_enabled:
        middleware.append(WebFetchMiddleware())

    if bash_tool_enabled:
        middleware.append(SandboxMiddleware(workspace=workspace))

    deferred_tools = deferred_tools_middleware(SUBAGENT_ALWAYS_LOADED_TOOLS, mcp_tools) if defers_tools else []
    middleware.extend([
        *deferred_tools,
        ToolHooksMiddleware(workspace=workspace, texts=hook_texts or HookTexts()),
        AnthropicPromptCachingMiddleware(),
        *inline_tool_definitions_middleware(deferred_tools),
    ])

    return middleware


def _build_detector_middleware(
    model: BaseChatModel,
    workspace: Workspace,
    fallback_models: list[BaseChatModel] | None = None,
    *,
    hook_texts: HookTexts | None = None,
) -> list:
    """Build the middleware stack for a code-review detector subagent.

    The narrowest stack DAIV builds: a read-only filesystem restricted to ``READ_ONLY_FS_TOOLS``
    (detectors only read the canonical diff and surrounding code for context) plus the shared
    subagent middleware, the plugins' hooks and a step budget that ends on a report. No sandbox tools, no
    git-platform middleware (detectors never post), no web tools, and no ``TodoListMiddleware``.

    Having no sandbox tools is what makes the read-only contract structural rather than prompt-level: with
    no shell reachable, a detector cannot mutate the shared workspace even if its charter is ignored
    or overridden by injected repository content. Each detector returns its markdown report as its
    final message directly to the review orchestrator.
    """
    return [
        DAIVFilesystemMiddleware(
            backend=workspace.backend,
            custom_tool_descriptions=CUSTOM_TOOL_DESCRIPTIONS,
            tools=READ_ONLY_FS_TOOLS,
            skill_text=workspace.skills.text,
            hook_texts=hook_texts,
            _permissions=READ_ONLY_PERMISSIONS,
        ),
        *_shared_subagent_middleware(
            model,
            workspace.backend,
            fallback_models,
            hook_texts=hook_texts,
            step_budget=StepBudgetMiddleware(final_report=True),
        ),
        ToolHooksMiddleware(workspace=workspace, texts=hook_texts or HookTexts()),
        AnthropicPromptCachingMiddleware(),
    ]


def load_builtin_code_review_detectors(
    model: BaseChatModel,
    workspace: Workspace,
    working_directory: str,
    fallback_models: list[BaseChatModel] | None = None,
    *,
    agents_dir: Path = CODE_REVIEW_AGENTS_PATH,
    expected_names: tuple[str, ...] = CODE_REVIEW_DETECTOR_NAMES,
    configured_models: ConfiguredModels | None = None,
    inherited: ModelChoice = EMPTY_CHOICE,
    hook_texts: HookTexts | None = None,
) -> list[CompiledSubAgent]:
    """Compile the code-review detector subagents from their charter markdown files.

    Each ``*.md`` under ``agents_dir`` (shipped inside the code-review skill) becomes a
    detector subagent whose body is its system prompt, with a read-only middleware stack;
    each returns its markdown report as its final message to the review orchestrator. A
    charter that fails to parse (or names an invalid model) is skipped and logged — the
    review then runs with the detectors that loaded. The loaded detectors appear in the
    ``task`` tool's available-agents list, and the skill reports any applicable detector
    missing from it as an uncovered dimension in the review body. Any shortfall against
    ``expected_names`` — whether a charter failed to compile or was never there — is logged at ERROR
    with the names, so a degraded deploy is visible server-side too. Note that ``expected_names`` is
    only the roster the load is reconciled against for that log; it does not affect which charters
    compile (``agents_dir`` decides that), so a test overriding one should override both.

    There is deliberately no ``runtime`` parameter: unlike the general-purpose and custom subagent
    builders, the detector stack has no ``GitPlatformMiddleware`` — detectors never post — so it
    needs nothing from the run context.

    A detector's model and thinking level are each the first set of: its ``configured_models`` entry, its charter's
    ``model:`` / ``thinking_level:``, ``inherited`` (the code-review skill's resolved choice), the run's (see
    ``ConfiguredModels.for_subagent``). A detector not on the run's own model falls back to it before
    ``fallback_models``.
    """
    configured_models = configured_models or ConfiguredModels("subagent")
    if not agents_dir.is_dir():
        # Louder than a single failed charter: this is the whole capability gone, every dimension
        # uncovered, and a review would run with no detectors at all.
        logger.error("Code-review detector dir %s not found; skipping all detector subagents", agents_dir)
        return []

    detectors: list[CompiledSubAgent] = []
    failed: list[str] = []  # charter file stems that were present but didn't compile

    for md_file in sorted(agents_dir.glob("*.md")):
        try:
            content = md_file.read_text(encoding="utf-8")
        except OSError:
            logger.warning("Could not read detector charter %s; skipping", md_file)
            failed.append(md_file.stem)
            continue

        parsed = _parse_subagent_frontmatter(content, str(md_file))
        if parsed is None:
            failed.append(md_file.stem)
            continue

        frontmatter, body = parsed

        declared = parse_model_choice(frontmatter, source=str(md_file), log_level=logging.WARNING)
        try:
            detector_model = configured_models.for_subagent(frontmatter["name"], declared, model, inherited=inherited)
        except ValueError:
            # Unknown/empty model spec — a charter config typo. Skip just this detector.
            logger.warning("Skipping detector %s: invalid model '%s'", md_file, declared.model)
            failed.append(md_file.stem)
            continue
        except Exception:
            # Anything else (disabled provider, missing API key, SDK init failure) is an
            # environment problem, not a bad charter. Don't mislabel it "invalid model" —
            # log the full traceback so it's distinguishable, then skip rather than abort
            # the whole agent build over one detector.
            logger.exception("Skipping detector %s: failed to initialize model '%s'", md_file, declared.model)
            failed.append(md_file.stem)
            continue

        detector_fallbacks = list(fallback_models or [])
        if detector_model is not model:
            detector_fallbacks.insert(0, model)
        middleware = _build_detector_middleware(detector_model, workspace, detector_fallbacks, hook_texts=hook_texts)
        detectors.append(
            _compile_subagent(
                name=frontmatter["name"],
                description=frontmatter["description"],
                model=detector_model,
                body=body,
                middleware=middleware,
                working_directory=working_directory,
                # A detector that fails must cost one dimension, not the whole review.
                guard_step_limit=DETECTOR_STEP_LIMIT,
            )
        )
        logger.info("Loaded code-review detector '%s' from %s", frontmatter["name"], md_file)

    # Ground-truth reconciliation against the expected roster, not against the directory listing:
    # a charter that is present but doesn't compile lands in `failed`, while one that was renamed,
    # deleted, or never packaged leaves no trace in this loop at all. Both are a degraded review (a
    # whole dimension silently absent), so both are surfaced at ERROR with names — actionable from
    # logs and independent of what the model reports in the review body.
    missing = sorted(set(expected_names) - {detector["name"] for detector in detectors} - set(failed))
    if failed or missing:
        logger.error(
            "Code-review detectors unavailable: failed=%s absent=%s (loaded %d/%d expected)",
            ", ".join(failed) or "-",
            ", ".join(missing) or "-",
            len(detectors),
            len(expected_names),
        )

    return detectors


def create_general_purpose_subagent(
    model: BaseChatModel,
    workspace: Workspace,
    runtime: RuntimeCtx,
    working_directory: str,
    web_search_enabled: bool = True,
    web_fetch_enabled: bool = True,
    fallback_models: list[BaseChatModel] | None = None,
    mcp_tools: list[BaseTool] | None = None,
    hook_texts: HookTexts | None = None,
) -> CompiledSubAgent:
    """
    Create the general purpose subagent for the DAIV agent.
    """
    runnable = create_agent(
        model=model,
        tools=direct_mcp_tools(mcp_tools),
        system_prompt=_general_purpose_system_prompt(working_directory),
        middleware=_build_general_purpose_middleware(
            model,
            workspace,
            runtime,
            web_search_enabled,
            web_fetch_enabled,
            fallback_models,
            mcp_tools=mcp_tools,
            hook_texts=hook_texts,
        ),
        name=GENERAL_PURPOSE_NAME,
    )
    return CompiledSubAgent(name=GENERAL_PURPOSE_NAME, description=GENERAL_PURPOSE_DESCRIPTION, runnable=runnable)


def _explore_system_prompt(working_directory: str) -> str:
    root = working_directory.rstrip("/") + "/"
    return f"""\
You are a file search specialist for DAIV. You excel at thoroughly navigating and exploring codebases.

Your working directory is {root}.

You can only read and search. You have no tools that create, edit, move or delete files or run commands.

Your strengths:
- Rapidly finding files using glob patterns
- Searching code and text with powerful regex patterns
- Reading and analyzing file contents

Guidelines:
- Use `glob` for broad file pattern matching
- Use `grep` for searching file contents with regex
- Use `read_file` when you know the specific file path you need to read
- Adapt your search approach based on the thoroughness level specified by the caller
- CRITICAL: All file paths in your response MUST be absolute paths exactly as returned by the tools (e.g., {root}src/app/utils.py). Never strip prefixes or convert to relative paths — the caller uses your paths directly in tool calls.
- For clear communication, avoid using emojis
- Communicate your final report directly as a regular message - do NOT attempt to create files

NOTE: You are meant to be a fast agent that returns output as quickly as possible. In order to achieve this you must:

- Make efficient use of the tools that you have at your disposal: be smart about how you search for files and implementations
- Wherever possible you should try to spawn multiple parallel tool calls for grepping and reading files

Complete the user's search request efficiently and report your findings clearly.

{filesystem_absolute_path_directive(working_directory)}
"""  # noqa: E501


EXPLORE_SUBAGENT_DESCRIPTION = """Fast agent specialized for exploring codebases. Use this when you need to quickly find files by patterns (eg. "src/components/**/*.tsx"), search code for keywords (eg. "API endpoints"), or answer questions about the codebase (eg. "how do API endpoints work?"). When calling this agent, specify the desired thoroughness level: "quick" for basic searches, "medium" for moderate exploration, or "very thorough" for comprehensive analysis across multiple locations and naming conventions."""  # noqa: E501


def create_explore_subagent(
    workspace: Workspace,
    working_directory: str,
    *,
    model: BaseChatModel,
    fallback_models: list[BaseChatModel] | None = None,
    hook_texts: HookTexts | None = None,
) -> CompiledSubAgent:
    """
    Create the explore subagent on ``model``.
    """
    middleware: list[AgentMiddleware[Any, Any, Any]] = [
        TodoListMiddleware(system_prompt=WRITE_TODOS_SYSTEM_PROMPT),
        DAIVFilesystemMiddleware(
            backend=workspace.backend,
            custom_tool_descriptions=CUSTOM_TOOL_DESCRIPTIONS,
            tools=READ_ONLY_FS_TOOLS,
            skill_text=workspace.skills.text,
            hook_texts=hook_texts,
            _permissions=[*READ_ONLY_PERMISSIONS, *(workspace.fs_permissions or [])],
        ),
        *_shared_subagent_middleware(model, workspace.backend, fallback_models, hook_texts=hook_texts),
        ToolHooksMiddleware(workspace=workspace, texts=hook_texts or HookTexts()),
        AnthropicPromptCachingMiddleware(),
    ]

    runnable = create_agent(
        model=model,
        tools=[],
        system_prompt=_explore_system_prompt(working_directory),
        middleware=middleware,
        name=EXPLORE_NAME,
    )
    return CompiledSubAgent(name=EXPLORE_NAME, description=EXPLORE_SUBAGENT_DESCRIPTION, runnable=runnable)


def _parse_subagent_frontmatter(content: str, file_path: str) -> tuple[dict, str] | None:
    """
    Parse YAML frontmatter and body from a subagent markdown file.

    Pure format validation — it deliberately does not enforce ``BUILTIN_SUBAGENT_NAMES``. Whether a
    reserved name is allowed depends on who is loading, not on the file: the builtin loaders compile
    reserved names by definition, while per-repo sources must not shadow them. That check therefore
    lives in ``load_custom_subagents``, the only caller reading untrusted definitions.

    Args:
        content: The full file content.
        file_path: Path to the file (for logging).

    Returns:
        Tuple of (frontmatter dict, body string), or None if parsing fails.
    """
    match = FRONTMATTER_RE.match(content)
    if not match:
        logger.warning("Skipping %s: no valid YAML frontmatter found", file_path)
        return None

    try:
        frontmatter = yaml.safe_load(match.group(1))
    except yaml.YAMLError as e:
        logger.warning("Invalid YAML in %s: %s", file_path, e)
        return None

    if not isinstance(frontmatter, dict):
        logger.warning("Skipping %s: frontmatter is not a mapping", file_path)
        return None

    name = str(frontmatter.get("name", "")).strip()
    description = str(frontmatter.get("description", "")).strip()
    if not name or not description:
        logger.warning("Skipping %s: missing required 'name' or 'description'", file_path)
        return None

    frontmatter["name"] = name
    frontmatter["description"] = description

    body = content[match.end() :].strip()
    if not body:
        logger.warning("Skipping %s: empty body (system prompt)", file_path)
        return None

    return frontmatter, body


class SubagentGuard:
    """Runs a subagent within ``step_limit`` and turns any failure into an ``ERROR:`` report for the parent.

    deepagents' ``task`` tool awaits the subagent's ``ainvoke`` with no error handling, and
    ``create_agent`` builds its ``ToolNode`` without ``handle_tool_errors``, so whatever a subagent
    raises — a ``GraphRecursionError``, an exhausted model fallback chain, a sandbox transport error —
    propagates out of the ToolNode and kills the whole parent run, discarding every sibling detector's
    completed work.

    Catching it here makes a crash look exactly like the LoopBreaker's ``terminal="error"`` path:
    deepagents forwards the last non-empty ``AIMessage`` text as the ``task`` result, and this one
    opens with ``ERROR:`` — the sentinel the code-review orchestrator classifies as a failed
    detector (an uncovered dimension, so the review is marked ``partial`` and the next run re-covers
    the span) rather than a clean pass. A final reply without text gets the same report, because
    deepagents would forward an earlier remark in its place. The report names the kind of failure only:
    the exception goes to the log.

    ``BaseException`` is deliberately not caught: ``asyncio.CancelledError`` and ``KeyboardInterrupt``
    must stay fatal.
    """

    def __init__(self, runnable: Runnable, name: str, step_limit: int) -> None:
        self._runnable = runnable
        self._name = name
        self._step_limit = step_limit

    def as_runnable(self) -> Runnable:
        return RunnableLambda(self._invoke, afunc=self._ainvoke, name=f"{self._name}-guarded")

    def _invoke(self, state: dict, config: RunnableConfig) -> dict:
        try:
            return self._checked(self._runnable.invoke(state, self._limited(config)))
        except Exception as exc:
            return self._crashed(exc)

    async def _ainvoke(self, state: dict, config: RunnableConfig) -> dict:
        try:
            return self._checked(await self._runnable.ainvoke(state, self._limited(config)))
        except Exception as exc:
            return self._crashed(exc)

    def _limited(self, config: RunnableConfig) -> RunnableConfig:
        # Set on the call: the parent run's limit wins over one bound with ``with_config``.
        return {**config, "recursion_limit": min(self._step_limit, config["recursion_limit"])}

    def _checked(self, result: dict) -> dict:
        last = result["messages"][-1]
        if isinstance(last, AIMessage) and last.text.strip():
            return result
        logger.error(
            "Subagent '%s' ended without a report (finish_reason=%s)",
            self._name,
            last.response_metadata.get("finish_reason") or last.response_metadata.get("stop_reason"),
        )
        return {**result, "messages": [*result["messages"], self._error("its final reply was empty")]}

    def _crashed(self, exc: Exception) -> dict:
        logger.error("Subagent '%s' crashed; returning it to the parent as a failed subagent", self._name, exc_info=exc)
        if isinstance(exc, GraphRecursionError):
            reason = "it reached its step limit"
        elif is_model_call_error(exc):
            reason = "a call to its model failed"
        else:
            reason = "an internal error stopped it"
        return {"messages": [self._error(reason)]}

    def _error(self, reason: str) -> AIMessage:
        return AIMessage(content=f"ERROR: subagent '{self._name}' produced no report: {reason}.")


def _compile_subagent(
    *,
    name: str,
    description: str,
    model: BaseChatModel,
    body: str,
    middleware: list,
    working_directory: str,
    tools: list[BaseTool] | None = None,
    guard_step_limit: int | None = None,
) -> CompiledSubAgent:
    """Compile a system-prompt body + middleware stack into a ``CompiledSubAgent``.

    Shared by ``load_custom_subagents`` (per-repo markdown subagents) and
    ``load_builtin_code_review_detectors`` (skill-shipped detector charters). ``tools`` binds
    extra tools directly on the model (used by custom subagents to eagerly bind MCP tools when
    deferral is off); detectors pass none. This helper deliberately exposes no ``response_format``:
    both kinds of subagent are prose reporters, and a schema would force ``tool_choice="any"`` and
    remove their natural text stop. ``guard_step_limit`` wraps the compiled graph in a ``SubagentGuard``
    with that limit; detectors opt in because the review must survive one failed dimension.
    """
    runnable = create_agent(
        model=model,
        tools=tools or [],
        system_prompt=f"{body}\n\n{filesystem_absolute_path_directive(working_directory)}",
        middleware=middleware,
        name=name,
    )
    for step_budget in middleware:
        if isinstance(step_budget, StepBudgetMiddleware):
            step_budget.bind(runnable)
    if guard_step_limit is not None:
        runnable = SubagentGuard(runnable, name, guard_step_limit).as_runnable()
    return CompiledSubAgent(name=name, description=description, runnable=runnable)


def _with_only(tools: AgentTools, stack: list[AgentMiddleware[Any, Any, Any]]) -> list[AgentMiddleware[Any, Any, Any]]:
    """``stack`` with only the ``tools`` an agent may use. A middleware that loses every tool goes, and its prompt with
    it, except the filesystem's, which also keeps large tool results out of the history."""
    kept = []
    for middleware in stack:
        if offered := getattr(middleware, "tools", None):
            middleware.tools = tools.only(offered)
            if not middleware.tools and not isinstance(middleware, DAIVFilesystemMiddleware):
                continue
        kept.append(middleware)
    return kept


def _compiled_on_first_use(build: Callable[[], Runnable]) -> Runnable:
    """The subagent that ``build`` compiles, once, when a run first delegates to it. Compiling blocks the event loop for
    tens of milliseconds, and a run's plugins can bring hundreds of agents."""
    compiled = cache(build)

    # Neither takes the ``config``: passed on, the parent run's step limit would win over the subagent's own.
    def invoke(state: dict) -> dict:
        return compiled().invoke(state)

    async def ainvoke(state: dict) -> dict:
        return await compiled().ainvoke(state)

    return RunnableLambda(invoke, afunc=ainvoke)


async def load_plugin_subagents(
    subagents: PluginSubagents,
    model: BaseChatModel,
    workspace: Workspace,
    runtime: RuntimeCtx,
    working_directory: str,
    web_search_enabled: bool = True,
    web_fetch_enabled: bool = True,
    fallback_models: list[BaseChatModel] | None = None,
    mcp_tools: list[BaseTool] | None = None,
    *,
    configured_models: ConfiguredModels,
    models: AgentModels,
    hook_texts: HookTexts | None = None,
) -> list[CompiledSubAgent]:
    """The run's plugin ``subagents``: a general-purpose one each, with its own prompt, on the model of ``models`` its
    file asks for and with only the tools its file allows.

    One whose file lists ``tools`` has them all bound, since a ``tool_search`` is not among them.
    """

    def compile_one(subagent: PluginSubagent, prompt: str) -> Runnable:
        tools = AgentTools(subagent.agent)
        subagent_mcp_tools = tools.only_mcp(mcp_tools or ())
        specs = models.specs(subagent.name, subagent.agent.model)
        subagent_model = configured_models.for_plugin_subagent(subagent.name, specs, model)
        middleware = _build_general_purpose_middleware(
            subagent_model,
            workspace,
            runtime,
            web_search_enabled,
            web_fetch_enabled,
            fallback_models,
            mcp_tools=subagent_mcp_tools,
            hook_texts=hook_texts,
            defers_tools=not tools.is_limited,
        )
        return _compile_subagent(
            name=subagent.name,
            description=subagent.description,
            model=subagent_model,
            body=prompt,
            middleware=_with_only(tools, middleware),
            working_directory=working_directory,
            tools=subagent_mcp_tools if tools.is_limited else direct_mcp_tools(subagent_mcp_tools),
        )["runnable"]

    return [
        CompiledSubAgent(
            name=subagent.name,
            description=subagent.description,
            runnable=_compiled_on_first_use(partial(compile_one, subagent, prompt)),
        )
        for subagent, prompt in await subagents.aload(workspace.backend)
    ]


async def load_custom_subagents(
    model: BaseChatModel,
    workspace: Workspace,
    runtime: RuntimeCtx,
    sources: list[str],
    working_directory: str,
    web_search_enabled: bool = True,
    web_fetch_enabled: bool = True,
    fallback_models: list[BaseChatModel] | None = None,
    mcp_tools: list[BaseTool] | None = None,
    *,
    configured_models: ConfiguredModels | None = None,
    plugin_names: Collection[str] = (),
    hook_texts: HookTexts | None = None,
) -> list[CompiledSubAgent]:
    """
    Load custom subagents from markdown files in the given source paths.

    Each source path is scanned for .md files. Each file should contain YAML frontmatter
    with ``name`` and ``description`` fields, and a markdown body that becomes the system prompt.

    Args:
        model: The default model to use for custom subagents.
        workspace: The run's workspace; its backend lists and reads the definitions, and each subagent works in it.
        runtime: The runtime context.
        sources: List of paths to scan for subagent definitions.
        working_directory: The run's absolute repo root (e.g. ``/workspace/repo/``), baked into the
            subagent's filesystem path directive so it addresses files under the right root.
        web_search_enabled: Whether to enable web search middleware.
        web_fetch_enabled: Whether to enable web fetch middleware.
        fallback_models: Optional fallback models for model failover.
        mcp_tools: The parent agent's MCP toolset, exposed to each custom subagent (deferred behind
            tool_search when deferral is on, bound directly when off) so a delegated MCP call works.
        configured_models: The run's subagent models; an entry beats the file's ``model:`` (see
            ``ConfiguredModels.for_subagent``).
        plugin_names: The names of the run's plugin subagents, which win over a file's.
        hook_texts: The run's hook text.

    Returns:
        List of CompiledSubAgent dicts for the loaded custom subagents; none from a workspace that is not ready (a turn
        that skips the sandbox).
    """
    subagents: list[CompiledSubAgent] = []
    if not workspace.is_ready:
        return subagents

    configured_models = configured_models or ConfiguredModels("subagent")
    for source_path in sources:
        try:
            result = await workspace.backend.als(source_path)
        except Exception:
            logger.debug("Could not list %s, skipping custom subagents from this source", source_path)
            continue

        md_files = [
            item["path"] for item in (result.entries or []) if not item.get("is_dir") and item["path"].endswith(".md")
        ]
        if not md_files:
            continue

        responses = await workspace.backend.adownload_files(md_files)

        for file_path, response in zip(md_files, responses, strict=True):
            if response.error:
                continue
            if response.content is None:
                continue

            try:
                content = response.content.decode("utf-8")
            except UnicodeDecodeError as e:
                logger.warning("Error decoding %s: %s", file_path, e)
                continue

            parsed = _parse_subagent_frontmatter(content, file_path)
            if parsed is None:
                continue

            frontmatter, body = parsed

            # These definitions come from the repository under review, so a name collision here
            # would let a repo shadow a built-in — swapping out `general-purpose` or a `cr-*`
            # detector for its own prompt. The builtin loaders compile reserved names on purpose,
            # which is why this guard sits on the untrusted path rather than in the shared parser.
            if frontmatter["name"] in BUILTIN_SUBAGENT_NAMES:
                logger.warning(
                    "Skipping %s: name '%s' conflicts with a built-in subagent", file_path, frontmatter["name"]
                )
                continue
            if frontmatter["name"] in plugin_names:
                logger.warning("Skipping %s: a plugin's subagent is named '%s'", file_path, frontmatter["name"])
                continue

            declared = parse_model_choice(frontmatter, source=file_path, log_level=logging.WARNING)
            try:
                subagent_model = configured_models.for_subagent(frontmatter["name"], declared, model)
            except Exception:
                logger.warning("Skipping %s: invalid model '%s'", file_path, declared.model)
                continue

            middleware = _build_general_purpose_middleware(
                subagent_model,
                workspace,
                runtime,
                web_search_enabled,
                web_fetch_enabled,
                fallback_models,
                mcp_tools=mcp_tools,
                hook_texts=hook_texts,
            )
            subagents.append(
                _compile_subagent(
                    name=frontmatter["name"],
                    description=frontmatter["description"],
                    model=subagent_model,
                    body=body,
                    middleware=middleware,
                    working_directory=working_directory,
                    tools=direct_mcp_tools(mcp_tools),
                )
            )

            logger.info("Loaded custom subagent '%s' from %s", frontmatter["name"], file_path)

    return subagents
