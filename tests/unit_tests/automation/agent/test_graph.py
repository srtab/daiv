from __future__ import annotations

from contextlib import ExitStack
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from django.utils import timezone

import pytest
from deepagents import create_deep_agent
from deepagents.backends import StateBackend
from deepagents.middleware.memory import MemoryMiddleware
from langchain.agents.middleware import ModelFallbackMiddleware, ModelRequest, ModelResponse
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool

from automation.agent.artifacts import FETCH_ARTIFACT_TOOL_NAME, PUBLISH_ARTIFACT_TOOL_NAME
from automation.agent.constants import BROWSER_TOOL_NAMES
from automation.agent.graph import ALWAYS_LOADED_TOOLS, DAIVSystemPromptMiddleware, create_daiv_agent
from automation.agent.middlewares.artifacts import ArtifactsMiddleware
from automation.agent.middlewares.ask_user_question import AskUserQuestionMiddleware
from automation.agent.middlewares.browser import BrowserMiddleware
from automation.agent.middlewares.deferred_tools import DeferredToolsMiddleware
from automation.agent.middlewares.ensure_response import ensure_non_empty_response
from automation.agent.middlewares.file_system import DAIVFilesystemMiddleware
from automation.agent.middlewares.loop_breaker import LoopBreakerMiddleware
from automation.agent.middlewares.memory import AgentsMemoryMiddleware
from automation.agent.middlewares.sandbox import BASH_TOOL_NAME, SandboxMiddleware
from automation.agent.middlewares.step_budget import StepBudgetMiddleware
from automation.agent.middlewares.summarization import build_summarization_middleware
from automation.agent.middlewares.tool_media import ToolMediaMiddleware
from automation.agent.middlewares.truncated_response import TruncatedResponseMiddleware
from automation.agent.prompts import AGENTS_MEMORY_SYSTEM_PROMPT
from automation.agent.questions import ASK_USER_QUESTION_TOOL_NAME
from automation.agent.session_links import SessionLinks
from automation.agent.workspace.backends import WORKSPACE_FENCE_PERMISSIONS
from automation.agent.workspace.browser import SandboxBrowser
from automation.agent.workspace.disk import DiskWorkspace
from automation.agent.workspace.sandbox import SandboxWorkspace
from automation.agent.workspace.session import SandboxSession
from codebase.base import GitPlatform
from core.model_choice import EMPTY_CHOICE, ModelChoice
from tests.unit_tests.conftest import (
    FakeArtifactStore,
    FakeSandboxClient,
    FakeToolMediaStore,
    agent_settings,
    sandbox_spec,
    site_snapshot,
)

QUIET_OUTPUT_SECTION = """\
Go straight to the point. Try the simplest approach first without going in circles. Do not overdo it — but never skip verification to save time.

Keep your text output brief and direct. Lead with the answer or action, not the reasoning. Skip filler words, preamble, and unnecessary transitions. Do not restate what the user said — just do it. When explaining, include only what is necessary for the user to understand.

Focus text output on:
- Decisions that need the user's input
- High-level status updates at natural milestones
- Errors or blockers that change the plan

When a skill or subagent charter defines an exact format for your final message, that message contains only that format — the status update above is not licensed there. Begin with the format's first character. Never open with a tally of the work you did, a roll-call of what each subagent returned, or a lead-in to the deliverable that follows.

If you can say it in one sentence, don't use three. Prefer short, direct sentences over long explanations. This does not apply to code or tool calls."""  # noqa: E501


def _patches() -> dict[str, tuple[str, dict]]:
    return {
        "create_general_purpose": ("create_general_purpose_subagent", {}),
        "create_explore": ("create_explore_subagent", {}),
        "load_custom": ("load_custom_subagents", {"new": AsyncMock(return_value=[])}),
        "create_deep_agent": ("create_deep_agent", {}),
        "get_model": ("get_model", {}),
        "skills_middleware": ("SkillsMiddleware", {}),
        "git_middleware": ("GitMiddleware", {}),
        "git_platform_middleware": ("GitPlatformMiddleware", {}),
        "prompt_caching_middleware": ("AnthropicPromptCachingMiddleware", {}),
        "tool_call_logging_middleware": ("ToolCallLoggingMiddleware", {}),
        "summarization": ("build_summarization_middleware", {}),
        "declared_skill_choice": ("adeclared_skill_choice", {"new": AsyncMock(return_value=EMPTY_CHOICE)}),
    }


async def _build(workspace, *, site_overrides: dict | None = None, **agent_kwargs) -> SimpleNamespace:
    """Build the agent over ``workspace`` with its collaborators stubbed and return the stubs. The context's spec has a
    base image, so a disk workspace shows the mode is the workspace's, not the context's."""
    with ExitStack() as stack:
        mocks = {
            name: stack.enter_context(patch(f"automation.agent.graph.{target}", **kwargs))
            for name, (target, kwargs) in _patches().items()
        }
        stack.enter_context(patch("automation.agent.middlewares.deferred_tools.deferred_settings", ENABLED=False))
        site = site_snapshot(**{
            "agent_recursion_limit": 50,
            "agent_model_name": "m",
            "agent_fallback_model_name": "m",
            "agent_thinking_level": None,
            "web_fetch_enabled": False,
            "web_search_enabled": False,
            **(site_overrides or {}),
        })
        ctx = MagicMock()
        ctx.sandbox = sandbox_spec()
        ctx.config.context_file_name = "AGENTS.md"
        await create_daiv_agent(
            settings=agent_settings(site=site), ctx=ctx, workspace=workspace, auto_commit_changes=False, **agent_kwargs
        )
    return SimpleNamespace(**mocks)


def _disk_workspace() -> DiskWorkspace:
    ctx = MagicMock()
    ctx.gitrepo.working_dir = "/repo"
    return DiskWorkspace(ctx)


def _sandbox_workspace() -> tuple[SandboxWorkspace, FakeSandboxClient]:
    client = FakeSandboxClient.opened()
    return SandboxWorkspace(SandboxSession(client, sandbox_spec())), client


def _middleware(built: SimpleNamespace) -> list:
    return built.create_deep_agent.call_args.kwargs["middleware"]


def _filesystem_middleware(built: SimpleNamespace) -> DAIVFilesystemMiddleware:
    [middleware] = [m for m in _middleware(built) if isinstance(m, DAIVFilesystemMiddleware)]
    return middleware


async def test_disk_mode_builds_no_sandbox():
    """B10: a disk workspace gives the run no bash tool, the workspace fence, and copied global skills."""
    workspace = _disk_workspace()
    built = await _build(workspace)

    deep_agent_kwargs = built.create_deep_agent.call_args.kwargs
    assert deep_agent_kwargs["backend"] is workspace.backend
    assert deep_agent_kwargs["permissions"] == WORKSPACE_FENCE_PERMISSIONS
    assert _filesystem_middleware(built)._permissions == WORKSPACE_FENCE_PERMISSIONS
    assert not any(isinstance(m, SandboxMiddleware) for m in _middleware(built))
    assert not any(t.name == BASH_TOOL_NAME for m in _middleware(built) for t in getattr(m, "tools", None) or [])
    assert built.skills_middleware.call_args.kwargs["copy_global_skills"] is True
    assert built.git_middleware.call_args.kwargs["workspace"] is workspace
    assert built.create_general_purpose.call_args.args[1] is workspace
    assert built.create_explore.call_args.args[0] is workspace
    assert built.load_custom.await_args.kwargs["workspace"] is workspace


async def test_sandbox_mode_shares_one_workspace_across_the_run():
    """B6: the main agent's sandbox middleware and every subagent builder get the run's one workspace, so their files,
    shell and git all reach its one session."""
    workspace, client = _sandbox_workspace()
    built = await _build(workspace, artifact_store=FakeArtifactStore())

    [sandbox_middleware] = [m for m in _middleware(built) if isinstance(m, SandboxMiddleware)]
    assert (sandbox_middleware._bash, sandbox_middleware._session) == (workspace.bash, workspace.session)
    assert built.create_deep_agent.call_args.kwargs["backend"] is workspace.backend
    assert built.create_deep_agent.call_args.kwargs["permissions"] is workspace.fs_permissions
    assert _filesystem_middleware(built)._permissions == workspace.fs_permissions
    assert built.create_general_purpose.call_args.args[1] is workspace
    assert built.create_explore.call_args.args[0] is workspace
    assert built.load_custom.await_args.kwargs["workspace"] is workspace
    assert built.git_middleware.call_args.kwargs["workspace"] is workspace
    assert built.skills_middleware.call_args.kwargs["copy_global_skills"] is False
    [artifacts] = [m for m in _middleware(built) if isinstance(m, ArtifactsMiddleware)]
    assert artifacts._workspace is workspace
    assert client.calls == []


async def test_the_artifact_store_reaches_the_publish_tool():
    store = FakeArtifactStore()
    built = await _build(_disk_workspace(), artifact_store=store)

    [artifacts] = [m for m in _middleware(built) if isinstance(m, ArtifactsMiddleware)]
    assert artifacts._store is store


async def test_without_an_artifact_store_the_agent_has_no_artifact_tools():
    built = await _build(_disk_workspace())

    tools = [t.name for m in _middleware(built) for t in getattr(m, "tools", None) or []]
    assert not any(isinstance(m, ArtifactsMiddleware) for m in _middleware(built))
    assert PUBLISH_ARTIFACT_TOOL_NAME not in tools
    assert FETCH_ARTIFACT_TOOL_NAME not in tools


def _prompt_with_memory(built: SimpleNamespace, instructions: str) -> str:
    """The system prompt once the memory middleware, the last to append to it, has loaded ``instructions``."""
    [memory] = [m for m in _middleware(built) if isinstance(m, MemoryMiddleware)]
    request = ModelRequest(
        model=MagicMock(),
        messages=[],
        system_message=SystemMessage("base"),
        state={"memory_contents": {memory.sources[0]: instructions}},
        runtime=MagicMock(),
    )
    return memory.modify_request(request).system_message.text


@pytest.mark.parametrize("enabled", [True, False], ids=["links-on", "links-off"])
async def test_the_system_prompt_ends_on_the_sessions_url_and_the_switch_keeps_it_off_the_git_platform(enabled):
    url = "https://daiv.test/dashboard/sessions/t-1/"
    built = await _build(
        _disk_workspace(),
        site_overrides={"session_link_enabled": enabled},
        session_links=SessionLinks(detail=url, merge_request=f"{url}merge-request/"),
    )

    shared, link = _prompt_with_memory(built, "Run tests.").split("\n\n## Link to this session\n\n")
    assert "Run tests." in shared
    assert url not in shared
    assert url in link
    assert ("Links to DAIV are turned off" in link) is not enabled


async def test_a_run_without_session_links_has_no_link_section():
    assert "Link to this session" not in _prompt_with_memory(await _build(_disk_workspace()), "Run tests.")


async def test_memory_files_load_with_daivs_guidelines_not_deepagents():
    built = await _build(_disk_workspace())

    [memory] = [m for m in _middleware(built) if isinstance(m, MemoryMiddleware)]
    assert memory.sources == built.create_deep_agent.call_args.kwargs["memory"]
    system_prompt = _prompt_with_memory(built, "Run tests with `make test`.")
    assert "Run tests with `make test`." in system_prompt
    assert "change them only when the user asks you to" in system_prompt
    assert "edit_file" not in system_prompt


async def test_main_agent_summarizes_through_daivs_builder():
    workspace = _disk_workspace()
    built = await _build(workspace)

    assert built.summarization.return_value in _middleware(built)
    built.summarization.assert_called_once_with(built.get_model.return_value, workspace.backend)


def _final_stack(**deep_agent_kwargs) -> list:
    """The main agent's middleware as deepagents hands it to ``create_agent``, after merging DAIV's in."""
    with patch("deepagents.graph.create_agent") as create_agent:
        create_deep_agent(**deep_agent_kwargs)
    return create_agent.call_args.kwargs["middleware"]


def test_deepagents_puts_daivs_memory_and_summarization_in_its_default_slots():
    """``create_daiv_agent`` relies on deepagents merging same-named middleware in place, with ``memory=`` still
    passed so the memory slot exists. A deepagents change that appends instead brings its defaults back."""
    model = ChatAnthropic(model="claude-sonnet-4-5-20250929", api_key="sk-ant-not-used")
    backend = StateBackend()
    memory = AgentsMemoryMiddleware(backend, "/repo", "AGENTS.md", AGENTS_MEMORY_SYSTEM_PROMPT)
    summarization = build_summarization_middleware(model, backend)

    default = _final_stack(model=model, backend=backend, memory=memory.sources)
    merged = _final_stack(model=model, backend=backend, memory=memory.sources, middleware=[summarization, memory])

    assert [m.name for m in merged] == [m.name for m in default]
    assert merged.index(memory) == next(i for i, m in enumerate(default) if isinstance(m, MemoryMiddleware))
    assert summarization in merged


def test_the_memory_slot_appends_to_the_system_prompt_after_daivs_own_middleware():
    """The session's URL goes in that slot, so anything appended after it would leave the cache sessions share."""
    backend = StateBackend()
    memory = AgentsMemoryMiddleware(backend, "/repo", "AGENTS.md", AGENTS_MEMORY_SYSTEM_PROMPT)

    daiv_prompt = DAIVSystemPromptMiddleware()

    stack = _final_stack(
        model=ChatAnthropic(model="claude-sonnet-5-5", api_key="sk-ant-not-used"),
        backend=backend,
        memory=memory.sources,
        middleware=[memory, daiv_prompt],
    )

    assert stack.index(daiv_prompt) < stack.index(memory)


def test_ask_user_question_is_always_loaded():
    assert ASK_USER_QUESTION_TOOL_NAME in ALWAYS_LOADED_TOOLS


async def test_the_empty_reply_retry_runs_inside_the_reminder_middlewares():
    middleware = _middleware(await _build(_disk_workspace()))
    [loop_breaker] = [m for m in middleware if isinstance(m, LoopBreakerMiddleware)]
    [step_budget] = [m for m in middleware if isinstance(m, StepBudgetMiddleware)]

    retry = middleware.index(ensure_non_empty_response)
    assert middleware.index(loop_breaker) < retry
    assert middleware.index(step_budget) < retry


async def test_the_cut_off_reply_retry_runs_inside_the_empty_reply_retry():
    middleware = _middleware(await _build(_disk_workspace()))
    [truncated] = [m for m in middleware if isinstance(m, TruncatedResponseMiddleware)]

    assert truncated.terminal == "finalize"
    assert middleware.index(ensure_non_empty_response) < middleware.index(truncated)


async def test_the_step_budget_is_bound_to_the_built_graph():
    with patch.object(StepBudgetMiddleware, "bind", autospec=True) as bind:
        built = await _build(_disk_workspace())
    [step_budget] = [m for m in _middleware(built) if isinstance(m, StepBudgetMiddleware)]

    bind.assert_any_call(step_budget, built.create_deep_agent.return_value)


async def test_the_main_stack_logs_failed_models_and_bounds_tool_arguments():
    with patch("automation.agent.configured_models.get_model"):
        built = await _build(_disk_workspace(), site_overrides={"agent_fallback_model_name": "fallback"})

    names = [m.name for m in _middleware(built)]
    assert "LoggedModelFallbackMiddleware" in names
    assert "ToolArgumentBoundsMiddleware" in names


async def test_a_detector_pinned_to_the_runs_model_falls_back_past_it():
    site = {
        "agent_model_name": "m",
        "agent_thinking_level": "medium",
        "agent_fallback_model_name": "fallback",
        "agent_skill_models": {"code-review": ModelChoice(model="m", thinking_level="medium")},
    }
    with (
        patch("automation.agent.configured_models.get_model", side_effect=lambda **kwargs: MagicMock(**kwargs)),
        patch("automation.agent.subagents.create_agent") as create_agent,
    ):
        built = await _build(_disk_workspace(), site_overrides=site)

    detectors = [c.kwargs for c in create_agent.call_args_list if c.kwargs["name"].startswith("cr-")]
    assert detectors
    for detector in detectors:
        [fallback] = [m for m in detector["middleware"] if isinstance(m, ModelFallbackMiddleware)]
        assert detector["model"] is built.get_model.return_value
        assert [m.model for m in fallback.models] == ["fallback"]


@pytest.mark.parametrize(("arguments", "enabled"), [({}, True), ({"ask_user_enabled": False}, False)])
async def test_the_run_says_whether_the_agent_may_ask(arguments: dict, enabled: bool):
    built = await _build(_disk_workspace(), **arguments)

    [ask] = [m for m in _middleware(built) if isinstance(m, AskUserQuestionMiddleware)]
    assert ask._enabled is enabled


async def _rendered_daiv_system_prompt(tools: list) -> str:
    context = SimpleNamespace(
        bot_username="daiv",
        repository=SimpleNamespace(html_url="https://gitlab.test/group/repo"),
        git_platform=GitPlatform.GITLAB,
        repo=SimpleNamespace(current_ref="feature-x"),
    )
    request = ModelRequest(
        model=MagicMock(),
        messages=[],
        system_prompt=None,
        tools=tools,
        state=MagicMock(),
        runtime=SimpleNamespace(context=context),
    )
    seen: list[str] = []

    async def handler(req: ModelRequest) -> ModelResponse:
        seen.append(req.system_prompt or "")
        return ModelResponse(result=[])

    await DAIVSystemPromptMiddleware().awrap_model_call(request, handler)
    return seen[0]


async def test_system_prompt_gives_the_date_of_the_active_time_zone(monkeypatch):
    monkeypatch.setattr("django.utils.timezone.now", lambda: datetime(2026, 12, 31, 23, 30, tzinfo=UTC))

    with timezone.override(ZoneInfo("Europe/Berlin")):
        prompt = await _rendered_daiv_system_prompt([])

    assert "Today's date: 01 January, 2027" in prompt


async def test_system_prompt_names_the_ref_recorded_on_the_repo_handle():
    assert "https://gitlab.test/group/repo/-/blob/feature-x/" in await _rendered_daiv_system_prompt([])


@pytest.mark.parametrize(("ask_user_enabled", "asks"), [(True, True), (False, False)])
async def test_system_prompt_tells_the_agent_to_ask_only_when_it_can(ask_user_enabled: bool, asks: bool):
    tools = [SimpleNamespace(name=ASK_USER_QUESTION_TOOL_NAME)] if ask_user_enabled else []
    prompt = await _rendered_daiv_system_prompt(tools)

    assert ("ask before acting" in prompt) is asks
    assert ("Nobody can answer a question during this run" in prompt) is not asks


def _output_section(prompt: str) -> str:
    return prompt.partition("## Output efficiency\n")[2].partition("\n## Code References")[0].strip()


async def test_a_run_nobody_can_answer_is_asked_for_no_progress_updates():
    assert _output_section(await _rendered_daiv_system_prompt([])) == QUIET_OUTPUT_SECTION


async def test_a_run_somebody_can_answer_is_asked_for_progress_updates():
    section = _output_section(await _rendered_daiv_system_prompt([SimpleNamespace(name=ASK_USER_QUESTION_TOOL_NAME)]))

    assert "While you work, tell the user what you are doing." in section
    assert "Focus text output on:" not in section


async def test_the_tool_media_store_adds_the_middleware():
    store = FakeToolMediaStore()

    [kept] = [
        m
        for m in _middleware(await _build(_disk_workspace(), tool_media_store=store))
        if isinstance(m, ToolMediaMiddleware)
    ]
    without = [m for m in _middleware(await _build(_disk_workspace())) if isinstance(m, ToolMediaMiddleware)]

    assert kept._store is store
    assert without == []


def _browser_workspace() -> SandboxWorkspace:
    workspace, client = _sandbox_workspace()
    workspace.browser = SandboxBrowser(workspace.session, client, memory_bytes=2**30, cpus=1.0)
    return workspace


async def test_a_run_with_a_browser_gets_the_browser_tools_before_the_inline_definitions():
    workspace = _browser_workspace()
    middleware = _middleware(await _build(workspace, tool_media_store=FakeToolMediaStore()))

    [browser] = [m for m in middleware if isinstance(m, BrowserMiddleware)]
    [tool_media] = [m for m in middleware if isinstance(m, ToolMediaMiddleware)]
    [step_budget] = [m for m in middleware if isinstance(m, StepBudgetMiddleware)]
    assert browser._browser is workspace.browser
    assert middleware.index(tool_media) < middleware.index(browser) < middleware.index(step_budget)
    assert {t.name for t in browser.tools} == BROWSER_TOOL_NAMES


async def test_a_run_without_a_browser_gets_no_browser_middleware():
    workspace, _ = _sandbox_workspace()

    assert not any(isinstance(m, BrowserMiddleware) for m in _middleware(await _build(workspace)))


def test_the_browser_tools_are_deferred():
    assert not BROWSER_TOOL_NAMES & ALWAYS_LOADED_TOOLS


async def _first_request(workspace) -> ModelRequest:
    """The main agent's first model request as the deferred-tools middleware sends it, over the stack's real tools."""
    middleware = _middleware(
        await _build(workspace, site_overrides={"web_fetch_enabled": True, "web_search_enabled": True})
    )
    tools = [t for m in middleware for t in (getattr(m, "tools", None) or []) if isinstance(t, BaseTool)]
    context = SimpleNamespace(
        bot_username="daiv",
        repository=SimpleNamespace(html_url="https://gitlab.test/group/repo"),
        git_platform=GitPlatform.GITLAB,
        repo=SimpleNamespace(current_ref="main"),
    )
    model = ChatAnthropic(model="claude-sonnet-4-5-20250929", api_key="sk-ant-not-used")
    request = ModelRequest(
        model=model,
        messages=[HumanMessage(content="Fix the sign-up form.")],
        system_prompt=None,
        tools=tools,
        state={},
        runtime=SimpleNamespace(context=context),
    )
    deferred = DeferredToolsMiddleware(always_loaded=ALWAYS_LOADED_TOOLS, extra_tools=[], top_k_default=5, top_k_max=10)
    seen: list[ModelRequest] = []

    async def send(req: ModelRequest) -> ModelResponse:
        seen.append(req)
        return ModelResponse(result=[])

    async def defer(req: ModelRequest) -> ModelResponse:
        return await deferred.awrap_model_call(req, send)

    await DAIVSystemPromptMiddleware().awrap_model_call(request, defer)
    return seen[0]


def _input_size(request: ModelRequest) -> int:
    return len(request.system_prompt or "") + sum(len(str(convert_to_openai_tool(t))) for t in request.tools)


async def test_a_run_that_never_uses_the_browser_pays_only_three_index_lines():
    """SC-006: the browser adds no tool schema and no prompt to the first request, only its deferred-index lines."""
    off = await _first_request(_sandbox_workspace()[0])
    on = await _first_request(_browser_workspace())

    assert [t.name for t in on.tools] == [t.name for t in off.tools]
    off_lines = off.system_prompt.splitlines()
    added = [line for line in on.system_prompt.splitlines() if line not in off_lines]
    assert sorted(line.split(":", 1)[0] for line in added) == sorted(BROWSER_TOOL_NAMES)
    assert [line for line in on.system_prompt.splitlines() if line not in added] == off_lines
    assert sum(len(line) + 1 for line in added) / _input_size(off) < 0.02


def test_the_image_notice_replaces_deepagents_unsupported_content_middleware_in_place():
    from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware

    from automation.agent.middlewares.tool_media import ToolImageNoticeMiddleware

    model = ChatAnthropic(model="claude-sonnet-4-5-20250929", api_key="sk-ant-not-used")
    notice = ToolImageNoticeMiddleware()

    default = _final_stack(model=model, backend=StateBackend())
    merged = _final_stack(model=model, backend=StateBackend(), middleware=[notice])

    [slot] = [i for i, m in enumerate(default) if isinstance(m, UnsupportedContentMiddleware)]
    assert merged[slot] is notice
    assert [m for m in merged if isinstance(m, UnsupportedContentMiddleware)] == [notice]


async def test_the_main_agent_carries_the_image_notice():
    from automation.agent.middlewares.tool_media import ToolImageNoticeMiddleware

    assert any(isinstance(m, ToolImageNoticeMiddleware) for m in _middleware(await _build(_disk_workspace())))
