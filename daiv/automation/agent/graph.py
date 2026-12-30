from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, cast

from django.utils import timezone

from deepagents import create_deep_agent
from langchain.agents.middleware import AgentMiddleware, InterruptOnConfig, ModelRequest, TodoListMiddleware
from skills.constants import CODE_REVIEW_SKILL, SKILLS_PATH

from automation.agent.base import get_model
from automation.agent.configured_models import ConfiguredModels
from automation.agent.constants import (
    EXPLORE_MODEL_NAME,
    REPO_PATH,
    SKILLS_SOURCES,
    SKILLS_TOOL_NAME,
    SUBAGENTS_SOURCES,
)
from automation.agent.context import RuntimeCtx
from automation.agent.delegation import DELEGATE_JOBS_TOOL_NAME
from automation.agent.hooks.texts import HookTexts
from automation.agent.mcp.toolkits import bind_mcp_tools
from automation.agent.middlewares.artifacts import ArtifactsMiddleware
from automation.agent.middlewares.ask_user_question import AskUserQuestionMiddleware
from automation.agent.middlewares.context_usage import ContextUsageMiddleware
from automation.agent.middlewares.deferred_tools import (
    deferred_tools_middleware,
    direct_mcp_tools,
    inline_tool_definitions_middleware,
)
from automation.agent.middlewares.delegate_jobs import DelegateJobsMiddleware
from automation.agent.middlewares.ensure_response import ensure_non_empty_response
from automation.agent.middlewares.file_system import (
    CUSTOM_TOOL_DESCRIPTIONS,
    WORKSPACE_FS_TOOLS,
    DAIVFilesystemMiddleware,
    filesystem_absolute_path_directive,
)
from automation.agent.middlewares.git import GitMiddleware
from automation.agent.middlewares.git_platform import GitPlatformMiddleware
from automation.agent.middlewares.logging import ToolCallLoggingMiddleware
from automation.agent.middlewares.loop_breaker import LoopBreakerMiddleware
from automation.agent.middlewares.memory import AgentsMemoryMiddleware, RepositoryMemoryMiddleware
from automation.agent.middlewares.model_fallback import LoggedModelFallbackMiddleware
from automation.agent.middlewares.plugin_hooks import PluginHooksMiddleware
from automation.agent.middlewares.prompt_cache import AnthropicPromptCachingMiddleware
from automation.agent.middlewares.sandbox import BASH_TOOL_NAME, SandboxMiddleware
from automation.agent.middlewares.skills import SkillModelMiddleware, SkillsMiddleware
from automation.agent.middlewares.slash_commands import SlashCommandMiddleware
from automation.agent.middlewares.stable_prompt import StablePromptMiddleware
from automation.agent.middlewares.step_budget import StepBudgetMiddleware
from automation.agent.middlewares.summarization import build_summarization_middleware
from automation.agent.middlewares.tool_args import ToolArgumentBoundsMiddleware
from automation.agent.middlewares.tool_media import ToolImageNoticeMiddleware, ToolMediaMiddleware
from automation.agent.middlewares.truncated_response import TruncatedResponseMiddleware
from automation.agent.middlewares.web_fetch import WebFetchMiddleware
from automation.agent.middlewares.web_search import WebSearchMiddleware
from automation.agent.plugin_agents import PluginSubagents
from automation.agent.plugin_skills import PluginSkills
from automation.agent.profile import model_guidance
from automation.agent.profile import register as _register_harness_profile
from automation.agent.prompts import (
    AGENTS_MEMORY_SYSTEM_PROMPT,
    DAIV_SYSTEM_PROMPT,
    SESSION_LINK_SYSTEM_PROMPT,
    WRITE_TODOS_SYSTEM_PROMPT,
)
from automation.agent.questions import ASK_USER_QUESTION_TOOL_NAME
from automation.agent.sent_prompt import Fact
from automation.agent.subagents import (
    EXPLORE_NAME,
    GENERAL_PURPOSE_NAME,
    create_explore_subagent,
    create_general_purpose_subagent,
    load_builtin_code_review_detectors,
    load_custom_subagents,
    load_plugin_subagents,
)
from codebase.base import GitPlatform
from core.constants import BOT_NAME
from core.model_choice import EMPTY_CHOICE, ModelChoice

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain.agents.middleware import ModelResponse
    from langchain_core.tools import BaseTool
    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.store.base import BaseStore

    from automation.agent.agent_settings import AgentSettings
    from automation.agent.artifacts import ArtifactStore
    from automation.agent.delegation import JobDelegator
    from automation.agent.git_state import MergedCheck
    from automation.agent.session_links import SessionLinks
    from automation.agent.tool_media import ToolMediaStore
    from automation.agent.workspace.base import Workspace
    from automation.agent.workspace.browser import SandboxBrowser


logger = logging.getLogger("daiv.agent")

_register_harness_profile()


# Tools always bound to the model; everything else is deferred behind tool_search.
# DAIV-owned tool names reference their canonical constant (so a rename propagates here);
# deepagents/langchain-provided names (filesystem, write_todos, task) have no authoritative DAIV
# constant and stay as literals.
ALWAYS_LOADED_TOOLS = frozenset({
    "ls",
    "read_file",
    "write_file",
    "edit_file",
    "glob",
    "grep",
    BASH_TOOL_NAME,
    "write_todos",
    SKILLS_TOOL_NAME,
    "task",
    ASK_USER_QUESTION_TOOL_NAME,
    DELEGATE_JOBS_TOOL_NAME,
})


def _output_invariants_system_prompt(working_directory: str) -> str:
    """Output invariants keyed to the run's absolute repo prefix (always ``/workspace/repo/`` —
    unified across sandbox and disk-backed runs)."""
    prefix = working_directory.rstrip("/") + "/"
    return f"""\
<output_invariants>
- Show repository paths repo-relative in user-visible text (e.g. `daiv/core/utils.py:42`), never under "{prefix}".

{filesystem_absolute_path_directive(working_directory)}
</output_invariants>"""  # noqa: E501


class DAIVSystemPromptMiddleware(AgentMiddleware):
    """Opens the system prompt with DAIV's own instructions, ahead of what the middlewares outside it wrote."""

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        return await handler(request.override(system_prompt=await self._system_prompt(request)))

    async def prompt_facts(self, request: ModelRequest) -> list[Fact]:
        today = self._today()
        return [Fact(key="date", value=today, statement=f"Today's date: {today}.")]

    @staticmethod
    def _today() -> str:
        return timezone.localdate().strftime("%d %B, %Y")

    async def _system_prompt(self, request: ModelRequest) -> str:
        context = cast("RuntimeCtx", request.runtime.context)
        # Unified across modes: repo files live under /workspace/repo regardless of sandbox.
        working_directory = f"{REPO_PATH}/"

        tool_names = {tool.name for tool in request.tools}  # ty: ignore[missing-union-attribute]
        daiv_system_prompt = await DAIV_SYSTEM_PROMPT.aformat(
            current_date=self._today(),
            bot_name=BOT_NAME,
            bot_username=context.bot_username,
            repository_url=context.repository.html_url,
            gitlab_platform=context.git_platform == GitPlatform.GITLAB,
            github_platform=context.git_platform == GitPlatform.GITHUB,
            bash_tool_enabled=BASH_TOOL_NAME in tool_names,
            ask_user_enabled=ASK_USER_QUESTION_TOOL_NAME in tool_names,
            working_directory=working_directory,
            current_branch=context.repo.current_ref,
        )

        # Upstream's own prompt is emptied by the harness profile, but a model's ``system_prompt_suffix`` still arrives
        # here, after the blank lines that joined it to that empty prompt.
        inherited = (request.system_prompt or "").strip()

        return "\n\n".join(
            filter(
                None,
                (
                    _output_invariants_system_prompt(working_directory),
                    cast("str", daiv_system_prompt.content).strip(),
                    inherited,
                ),
            )
        )


def _session_link_system_prompt(session_links: SessionLinks, settings: AgentSettings) -> str:
    message = SESSION_LINK_SYSTEM_PROMPT.format(
        session_url=session_links.detail, allowed_on_git_platform=settings.features.session_link
    )
    return cast("str", message.content).strip()


def _browser_middleware(browser: SandboxBrowser) -> AgentMiddleware:
    # Imported here so Stagehand loads only in processes that run a browser.
    from automation.agent.middlewares.browser import BrowserMiddleware

    return BrowserMiddleware(browser=browser)


async def create_daiv_agent(
    *,
    settings: AgentSettings,
    ctx: RuntimeCtx,
    workspace: Workspace,
    artifact_store: ArtifactStore | None = None,
    tool_media_store: ToolMediaStore | None = None,
    mcp_tools: Sequence[BaseTool] = (),
    auto_commit_changes: bool = True,
    capture_patch: bool = False,
    checkpointer: BaseCheckpointSaver | None = None,
    store: BaseStore | None = None,
    debug: bool = False,
    interrupt_on: dict[str, bool | InterruptOnConfig] | None = None,
    middleware: list[AgentMiddleware] | None = None,
    ask_user_enabled: bool = True,
    session_links: SessionLinks | None = None,
    is_merged: MergedCheck | None = None,
    delegator: JobDelegator | None = None,
    fork_branch: bool = False,
):
    """
    Create the DAIV agent.

    Args:
        settings: The run's resolved agent settings: its model chains, recursion limit, web toggles and switches.
        ctx: The runtime context.
        workspace: Where the agent works, built by the run executor: the worker's clone, or the run's sandbox session.
        artifact_store: Where ``publish_artifact`` keeps files and ``fetch_artifact`` reads them; ``None`` leaves both
            tools out (the run executor always passes one).
        tool_media_store: Where the images and files of tool results are kept for the transcript; ``None`` keeps none.
        mcp_tools: The MCP servers' tools the agent gets, freshly listed by ``list_mcp_tools`` for this agent alone,
            which binds them to the workspace; empty leaves MCP tools out.
        auto_commit_changes: Whether to commit the changes to the repository when the agent finishes.
        capture_patch: Whether to expose the run's working-tree diff as ``model_patch`` in the
            output state at turn end. For eval harnesses; keep ``False`` for normal runs.
        checkpointer: The checkpointer to use for the agent.
        store: The store to use for the agent.
        debug: Whether to enable debug mode for the agent.
        interrupt_on: The interrupt on configuration for the agent.
        middleware: The middleware to use for the agent.
        ask_user_enabled: Whether the agent may stop to ask the user; off when nobody can answer during the run.
        session_links: The run's session links, for the agent to give when asked and, unless the settings turn them
            off, for the publish to put in the commit and the merge request; ``None`` runs without them.
        is_merged: Whether a merge request an earlier turn recorded was merged, from the run executor, so a run that has
            left its branch forgets it; ``None`` keeps it.
        delegator: What starts ``delegate_jobs`` sub-jobs, from the run executor unless the repository turns
            orchestration off; ``None`` binds no ``delegate_jobs`` tool.
        fork_branch: Whether the run publishes to a new branch and merge request even when the checked-out branch
            already has an open one; set for a delegated leg.

    Returns:
        The DAIV agent.
    """
    chain = settings.agent
    model = get_model(model=chain.names[0], thinking_level=chain.thinking_level)
    fallback_models = ConfiguredModels("fallback", chain=chain).fallbacks()

    bash_tool_enabled = workspace.bash is not None

    agent_root = REPO_PATH
    global_skills_source = SKILLS_PATH
    backend = workspace.backend

    # The run's absolute repo root, shared with subagents so their filesystem path directives name
    # the same root the main agent's prompt does (``DAIVSystemPromptMiddleware`` derives the same value).
    working_directory = f"{agent_root}/"
    plugin_subagents = PluginSubagents.of(workspace.plugins)
    stable_prompt = StablePromptMiddleware(
        model_guidance=model_guidance(model), mcp_tools=mcp_tools, plugin_subagents=plugin_subagents.lines
    )
    agents_memory = AgentsMemoryMiddleware(
        backend,
        agent_root,
        ctx.config.context_file_name,
        AGENTS_MEMORY_SYSTEM_PROMPT,
        session_prompt=_session_link_system_prompt(session_links, settings) if session_links else None,
        stable_prompt=stable_prompt,
    )

    # Bound before subagents are built so the general-purpose and custom subagents inherit the
    # parent's MCP toolset — otherwise a `task` delegation that calls an MCP tool fails with
    # "command not found". Explore and the code-review detectors stay deliberately scoped and don't
    # receive it.
    bind_mcp_tools(mcp_tools, backend)

    subagent_models = ConfiguredModels(
        "subagent", settings.subagent_models, chain=chain, builds={(chain.names[0], chain.thinking_level): model}
    )
    skill_models = ConfiguredModels("skill", settings.skill_models, chain=chain, builds=subagent_models.builds)
    review_skill = ctx.skills.loading.get(CODE_REVIEW_SKILL)
    declared = await asyncio.to_thread(lambda: review_skill.declared_choice) if review_skill else EMPTY_CHOICE
    code_review = skill_models.skill_choice(CODE_REVIEW_SKILL, skill_models.entry(CODE_REVIEW_SKILL), declared)
    general_purpose_model = subagent_models.for_subagent(GENERAL_PURPOSE_NAME, EMPTY_CHOICE, model)
    explore_model = subagent_models.for_subagent(
        EXPLORE_NAME, ModelChoice(model=EXPLORE_MODEL_NAME), model, never_skip=True
    )
    hook_texts = HookTexts.of(ctx.plugins)
    subagents = [
        create_general_purpose_subagent(
            general_purpose_model,
            workspace,
            ctx,
            working_directory,
            web_search_enabled=settings.web_search_enabled,
            web_fetch_enabled=settings.web_fetch_enabled,
            fallback_models=fallback_models,
            mcp_tools=mcp_tools,  # ty: ignore[invalid-argument-type]
            hook_texts=hook_texts,
        ),
        create_explore_subagent(
            workspace, working_directory, model=explore_model, fallback_models=fallback_models, hook_texts=hook_texts
        ),
    ]
    if ctx.skills.loads_review:
        subagents += load_builtin_code_review_detectors(
            model,
            workspace,
            working_directory,
            fallback_models=fallback_models,
            configured_models=subagent_models,
            inherited=code_review,
            hook_texts=hook_texts,
        )

    subagents += await load_plugin_subagents(
        plugin_subagents,
        model=model,
        workspace=workspace,
        runtime=ctx,
        working_directory=working_directory,
        web_search_enabled=settings.web_search_enabled,
        web_fetch_enabled=settings.web_fetch_enabled,
        fallback_models=fallback_models,
        mcp_tools=mcp_tools,  # ty: ignore[invalid-argument-type]
        configured_models=subagent_models,
        models=settings.plugin_agent_models,
        hook_texts=hook_texts,
    )
    custom_subagents = await load_custom_subagents(
        model=model,
        workspace=workspace,
        runtime=ctx,
        sources=[f"{agent_root}/{source}" for source in SUBAGENTS_SOURCES],
        working_directory=working_directory,
        web_search_enabled=settings.web_search_enabled,
        web_fetch_enabled=settings.web_fetch_enabled,
        fallback_models=fallback_models,
        mcp_tools=mcp_tools,  # ty: ignore[invalid-argument-type]
        configured_models=subagent_models,
        plugin_names=plugin_subagents.names,
        hook_texts=hook_texts,
    )
    subagents.extend(custom_subagents)

    deferred_tools = deferred_tools_middleware(ALWAYS_LOADED_TOOLS, mcp_tools)  # ty: ignore[invalid-argument-type]
    step_budget = StepBudgetMiddleware()
    ask_user_question_middleware = AskUserQuestionMiddleware(enabled=ask_user_enabled, stable_prompt=stable_prompt)
    skills_middleware = SkillsMiddleware(
        backend=backend,
        sources=[(global_skills_source, "Global"), *[f"{agent_root}/{source}" for source in SKILLS_SOURCES]],
        provisioning_errors=workspace.skills_provisioning_errors,
        configured_models=skill_models,
        plugin_skills=PluginSkills.of(workspace.plugins),
    )

    user_middleware: list[AgentMiddleware[Any, Any, Any]] = [
        # Replaces the FilesystemMiddleware create_deep_agent would auto-add: 0.7 merges custom
        # middleware into the base stack by ``.name``, taking the same slot and preserving order.
        # Passed only to restrict the toolset (see WORKSPACE_FS_TOOLS); ``_permissions`` must keep
        # mirroring the ``permissions=`` argument below, which still drives the HITL interrupt rules.
        DAIVFilesystemMiddleware(
            backend=backend,
            custom_tool_descriptions=CUSTOM_TOOL_DESCRIPTIONS,
            tools=WORKSPACE_FS_TOOLS,
            skill_text=workspace.skills.text,
            hook_texts=hook_texts,
            _permissions=workspace.fs_permissions,
        ),
        # Like the filesystem middleware above, these two take the slots of deepagents' same-named defaults.
        build_summarization_middleware(model, backend, hook_texts),
        agents_memory,
        # deepagents 0.7 no longer auto-adds TodoListMiddleware, so DAIV's instance is the only
        # source of write_todos and the harness profile excludes nothing here.
        TodoListMiddleware(system_prompt=WRITE_TODOS_SYSTEM_PROMPT),
        *([SlashCommandMiddleware(subagents=subagents)] if settings.features.slash_commands else []),
        *([SandboxMiddleware(workspace=workspace)] if bash_tool_enabled else []),
        skills_middleware,
        *([WebSearchMiddleware()] if settings.web_search_enabled else []),
        *([WebFetchMiddleware()] if settings.web_fetch_enabled else []),
        *([ArtifactsMiddleware(workspace=workspace, store=artifact_store)] if artifact_store is not None else []),
        *([ToolMediaMiddleware(store=tool_media_store)] if tool_media_store is not None else []),
        *([_browser_middleware(workspace.browser)] if workspace.browser is not None else []),
        # Takes the slot of deepagents' UnsupportedContentMiddleware, innermost, by name.
        ToolImageNoticeMiddleware(),
        *([DelegateJobsMiddleware(delegator=delegator)] if delegator is not None else []),
        *([LoggedModelFallbackMiddleware(fallback_models[0], *fallback_models[1:])] if fallback_models else []),
        # Inside the fallback and outside the deferred tools and context meter, which act on the model serving the call.
        SkillModelMiddleware(skill_models, run_model=model),
        # Web search/fetch, git-platform, and MCP tools are all deferred behind tool_search; only the
        # file/bash/todo core in ALWAYS_LOADED_TOOLS is eagerly bound.
        *deferred_tools,
        PluginHooksMiddleware(
            workspace=workspace, texts=hook_texts, refusers=(skills_middleware, ask_user_question_middleware)
        ),
        ask_user_question_middleware,
        # Before the caching middleware so the cache-control placement sees the final
        # message list, including any injected budget reminder.
        # finalize (not raise) on the parent: a raise would skip after_agent (publish/patch capture)
        # and discard work — the failure mode StepBudget guards against.
        LoopBreakerMiddleware(terminal="finalize"),
        step_budget,
        ContextUsageMiddleware(),
        AnthropicPromptCachingMiddleware(),
        ToolCallLoggingMiddleware(),
        ToolArgumentBoundsMiddleware(),
        ensure_non_empty_response,
        TruncatedResponseMiddleware(terminal="finalize"),
        GitMiddleware(
            workspace=workspace,
            settings=settings,
            auto_commit_changes=auto_commit_changes,
            capture_patch=capture_patch,
            session_links=session_links,
            is_merged=is_merged,
            fork_branch=fork_branch,
        ),
        GitPlatformMiddleware(git_platform=ctx.git_platform, backend=backend),
        DAIVSystemPromptMiddleware(),
        RepositoryMemoryMiddleware(enabled=settings.features.memory),
        *(middleware or []),
        # Its reminder joins the messages, so it goes before the inline definitions.
        stable_prompt,
        *inline_tool_definitions_middleware(deferred_tools),
    ]
    stable_prompt.bind(user_middleware)

    initial_tools = direct_mcp_tools(mcp_tools)  # ty: ignore[invalid-argument-type]

    deep_agent = create_deep_agent(
        model=model,
        tools=initial_tools,
        system_prompt=None,
        middleware=user_middleware,
        subagents=subagents,
        # Still needed: it makes deepagents build the memory slot ``agents_memory`` replaces. Without it the
        # instance would land ahead of the prompt-caching tail instead of after it.
        memory=agents_memory.sources,
        backend=backend,
        permissions=workspace.fs_permissions,
        interrupt_on=interrupt_on,
        context_schema=RuntimeCtx,
        checkpointer=checkpointer,
        store=store,
        debug=debug,
        name="DAIV Agent",
    )
    # recursion_limit counts supersteps, not turns: each before_model/after_model hook adds one to every
    # turn on top of the model and tools nodes, so a new hook shrinks the turn budget.
    step_budget.bind(deep_agent)
    return deep_agent.with_config({"recursion_limit": settings.recursion_limit})
