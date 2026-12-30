"""Tests for deepagent subagents.

After migrating to ``create_deep_agent``, the public factories return
``CompiledSubAgent`` dicts (``{name, description, runnable}``) — the middleware
stack is baked into the runnable. Middleware-composition tests therefore
exercise ``_build_general_purpose_middleware`` directly rather than introspect
the compiled runnable, which keeps coverage focused on DAIV's choices about
which middlewares to compose.
"""

import asyncio
import logging
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock, call, patch

from django.core.cache import cache

import openai
import pytest
from deepagents import create_deep_agent
from deepagents.backends import FilesystemBackend
from deepagents.backends.protocol import BackendProtocol
from deepagents.middleware.filesystem import FilesystemMiddleware, _check_fs_permission
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelFallbackMiddleware, ModelRequest, ModelResponse
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from langchain_openai import StreamChunkTimeoutError
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.config import get_config
from langgraph.errors import GraphRecursionError
from plugins.runs import RunPlugin

from automation.agent.agent_settings import ModelChain
from automation.agent.chat_models import ChatOpenRouter
from automation.agent.configured_models import ConfiguredModels
from automation.agent.deferred.conf import settings as deferred_settings
from automation.agent.hooks.texts import HookTexts
from automation.agent.middlewares.ask_user_question import AskUserQuestionMiddleware
from automation.agent.middlewares.file_system import READ_ONLY_PERMISSIONS, DAIVFilesystemMiddleware
from automation.agent.middlewares.git_platform import GitPlatformMiddleware
from automation.agent.middlewares.loop_breaker import LoopBreakerMiddleware
from automation.agent.middlewares.model_fallback import LoggedModelFallbackMiddleware
from automation.agent.middlewares.sandbox import SandboxMiddleware
from automation.agent.middlewares.step_budget import INCOMPLETE_REPORT_NOTICE
from automation.agent.middlewares.tool_args import ToolArgumentBoundsMiddleware
from automation.agent.middlewares.truncated_response import TRUNCATED_RESPONSE_NUDGE, TruncatedResponseMiddleware
from automation.agent.middlewares.web_fetch import WebFetchMiddleware
from automation.agent.middlewares.web_search import WebSearchMiddleware
from automation.agent.plugin_agents import AgentModels, PluginSubagents
from automation.agent.questions import ASK_USER_QUESTION_TOOL_NAME
from automation.agent.subagents import (
    SUBAGENT_ALWAYS_LOADED_TOOLS,
    SubagentGuard,
    _build_detector_middleware,
    _build_general_purpose_middleware,
    _compiled_on_first_use,
    create_explore_subagent,
    create_general_purpose_subagent,
    load_custom_subagents,
    load_plugin_subagents,
)
from automation.agent.workspace.backends import WORKSPACE_FENCE_PERMISSIONS
from codebase.base import GitPlatform
from core.model_choice import EMPTY_CHOICE, ModelChoice
from tests.unit_tests.automation.agent.agent_session import mcp_tool
from tests.unit_tests.automation.agent.configured_model_fakes import FakeModels
from tests.unit_tests.conftest import OPENROUTER_CACHE_SETTINGS, FakeWorkspace, model_attempts_with_failing_primary
from tests.unit_tests.plugins.helpers import plugin_json, read

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path


def _openrouter(model: str) -> ChatOpenRouter:
    return ChatOpenRouter(model=model, api_key="x")


def _workspace(backend, *, sandbox: bool) -> FakeWorkspace:
    """A workspace over ``backend``, shaped like a sandbox run's (a shell, a session, no fence) or a disk run's."""
    if sandbox:
        return FakeWorkspace(backend=backend, bash=Mock(), session=Mock())
    return FakeWorkspace(backend=backend, fs_permissions=WORKSPACE_FENCE_PERMISSIONS)


class TestGeneralPurposeMiddleware:
    """Tests for ``_build_general_purpose_middleware`` — the middleware composer."""

    @pytest.fixture
    def mock_backend(self):
        return Mock(spec=BackendProtocol)

    @pytest.fixture
    def mock_model(self):
        return Mock()

    @pytest.fixture
    def mock_runtime_ctx(self, tmp_path):
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        ctx = Mock()
        ctx.gitrepo.working_dir = str(repo_dir)
        return ctx

    def test_includes_full_stack_by_default(self, mock_model, mock_backend, mock_runtime_ctx):
        middleware = _build_general_purpose_middleware(
            mock_model,
            _workspace(mock_backend, sandbox=True),
            mock_runtime_ctx,
            web_search_enabled=True,
            web_fetch_enabled=True,
        )
        assert any(isinstance(m, FilesystemMiddleware) for m in middleware)
        assert any(isinstance(m, GitPlatformMiddleware) for m in middleware)
        assert any(isinstance(m, WebFetchMiddleware) for m in middleware)
        assert any(isinstance(m, WebSearchMiddleware) for m in middleware)
        sandbox_middlewares = [m for m in middleware if isinstance(m, SandboxMiddleware)]
        assert len(sandbox_middlewares) == 1

    def test_a_run_with_a_browser_gives_its_subagent_no_browser_tools(self, mock_model, mock_backend, mock_runtime_ctx):
        """Stagehand allows one client per browser, so only the main agent drives it."""
        from automation.agent.constants import BROWSER_TOOL_NAMES
        from automation.agent.middlewares.browser import BrowserMiddleware

        workspace = _workspace(mock_backend, sandbox=True)
        workspace.browser = Mock()
        middleware = _build_general_purpose_middleware(
            mock_model, workspace, mock_runtime_ctx, web_search_enabled=True, web_fetch_enabled=True
        )

        assert not any(isinstance(m, BrowserMiddleware) for m in middleware)
        tool_names = {t.name for m in middleware for t in getattr(m, "tools", None) or []}
        assert not tool_names & BROWSER_TOOL_NAMES

    def test_threads_the_workspace_into_sandbox_middleware(self, mock_model, mock_backend, mock_runtime_ctx):
        """The parent's workspace must reach the subagent's SandboxMiddleware: the subagent's bash tool runs through its
        shell, in the parent's session."""
        workspace = _workspace(mock_backend, sandbox=True)
        middleware = _build_general_purpose_middleware(
            mock_model, workspace, mock_runtime_ctx, web_search_enabled=True, web_fetch_enabled=True
        )
        sandbox_mw = next(m for m in middleware if isinstance(m, SandboxMiddleware))
        assert (sandbox_mw._bash, sandbox_mw._session) == (workspace.bash, workspace.session)

    def test_excludes_ask_user_question(self, mock_model, mock_backend, mock_runtime_ctx):
        """Subagents never get to ask the user: no AskUserQuestionMiddleware, and the tool name
        isn't in the always-loaded set that would otherwise expose it via deferred tools."""
        middleware = _build_general_purpose_middleware(
            mock_model,
            _workspace(mock_backend, sandbox=True),
            mock_runtime_ctx,
            web_search_enabled=True,
            web_fetch_enabled=True,
        )
        assert not any(isinstance(m, AskUserQuestionMiddleware) for m in middleware)
        assert ASK_USER_QUESTION_TOOL_NAME not in SUBAGENT_ALWAYS_LOADED_TOOLS

    def test_excludes_sandbox_when_disabled(self, mock_model, mock_backend, mock_runtime_ctx):
        middleware = _build_general_purpose_middleware(
            mock_model,
            _workspace(mock_backend, sandbox=False),
            mock_runtime_ctx,
            web_search_enabled=True,
            web_fetch_enabled=True,
        )
        assert not any(isinstance(m, SandboxMiddleware) for m in middleware)

    def test_excludes_web_search_middleware(self, mock_model, mock_backend, mock_runtime_ctx):
        middleware = _build_general_purpose_middleware(
            mock_model,
            _workspace(mock_backend, sandbox=True),
            mock_runtime_ctx,
            web_search_enabled=False,
            web_fetch_enabled=True,
        )
        assert not any(isinstance(m, WebSearchMiddleware) for m in middleware)

    def test_excludes_web_fetch_middleware(self, mock_model, mock_backend, mock_runtime_ctx):
        middleware = _build_general_purpose_middleware(
            mock_model,
            _workspace(mock_backend, sandbox=True),
            mock_runtime_ctx,
            web_search_enabled=True,
            web_fetch_enabled=False,
        )
        assert not any(isinstance(m, WebFetchMiddleware) for m in middleware)

    def test_includes_fallback_middleware_when_fallback_models_provided(
        self, mock_model, mock_backend, mock_runtime_ctx
    ):
        middleware = _build_general_purpose_middleware(
            mock_model,
            _workspace(mock_backend, sandbox=True),
            mock_runtime_ctx,
            web_search_enabled=True,
            web_fetch_enabled=True,
            fallback_models=[Mock(), Mock()],
        )
        assert any(isinstance(m, LoggedModelFallbackMiddleware) for m in middleware)
        assert any(isinstance(m, ToolArgumentBoundsMiddleware) for m in middleware)

    def test_excludes_fallback_middleware_when_no_fallback_models(self, mock_model, mock_backend, mock_runtime_ctx):
        middleware = _build_general_purpose_middleware(
            mock_model,
            _workspace(mock_backend, sandbox=True),
            mock_runtime_ctx,
            web_search_enabled=True,
            web_fetch_enabled=True,
        )
        assert not any(isinstance(m, ModelFallbackMiddleware) for m in middleware)

    def test_disk_mode_applies_workspace_fence(self, mock_model, mock_backend, mock_runtime_ctx):
        from deepagents.middleware.filesystem import FilesystemMiddleware

        middleware = _build_general_purpose_middleware(
            mock_model,
            _workspace(mock_backend, sandbox=False),
            mock_runtime_ctx,
            web_search_enabled=False,
            web_fetch_enabled=False,
        )
        fs = next(m for m in middleware if isinstance(m, FilesystemMiddleware))
        assert fs._permissions == WORKSPACE_FENCE_PERMISSIONS

    def test_sandbox_mode_has_no_fence(self, mock_model, mock_backend, mock_runtime_ctx):
        from deepagents.middleware.filesystem import FilesystemMiddleware

        middleware = _build_general_purpose_middleware(
            mock_model,
            _workspace(mock_backend, sandbox=True),
            mock_runtime_ctx,
            web_search_enabled=False,
            web_fetch_enabled=False,
        )
        fs = next(m for m in middleware if isinstance(m, FilesystemMiddleware))
        assert fs._permissions == []

    def test_includes_loop_breaker_with_error_terminal(self, mock_model, mock_backend, mock_runtime_ctx):
        middleware = _build_general_purpose_middleware(
            mock_model,
            _workspace(mock_backend, sandbox=True),
            mock_runtime_ctx,
            web_search_enabled=True,
            web_fetch_enabled=True,
        )
        breakers = [m for m in middleware if isinstance(m, LoopBreakerMiddleware)]
        assert len(breakers) == 1
        assert breakers[0].terminal == "error"

    def test_detector_stack_includes_loop_breaker_with_error_terminal(self, mock_model, mock_backend):
        middleware = _build_detector_middleware(mock_model, FakeWorkspace(mock_backend))
        breakers = [m for m in middleware if isinstance(m, LoopBreakerMiddleware)]
        assert len(breakers) == 1
        assert breakers[0].terminal == "error"

    def test_detector_stack_ends_a_cut_off_reply_with_error_terminal(self, mock_model, mock_backend):
        middleware = _build_detector_middleware(mock_model, FakeWorkspace(mock_backend))
        [truncated] = [m for m in middleware if isinstance(m, TruncatedResponseMiddleware)]
        assert truncated.terminal == "error"

    def test_detector_stack_uses_daiv_filesystem_middleware(self, mock_model, mock_backend):
        """The grep output-mode label lives on DAIV's filesystem subclass, so wiring the plain
        upstream middleware would hand the detectors grep tools with no label.
        """
        middleware = _build_detector_middleware(mock_model, FakeWorkspace(mock_backend))
        fs = [m for m in middleware if isinstance(m, FilesystemMiddleware)]
        assert fs and all(isinstance(m, DAIVFilesystemMiddleware) for m in fs)

    def test_general_purpose_stack_uses_daiv_filesystem_middleware(self, mock_model, mock_backend, mock_runtime_ctx):
        middleware = _build_general_purpose_middleware(
            mock_model,
            _workspace(mock_backend, sandbox=True),
            mock_runtime_ctx,
            web_search_enabled=False,
            web_fetch_enabled=False,
        )
        fs = [m for m in middleware if isinstance(m, FilesystemMiddleware)]
        assert fs and all(isinstance(m, DAIVFilesystemMiddleware) for m in fs)

    def test_stacks_summarize_through_daivs_builder(self, mock_model, mock_backend, mock_runtime_ctx):
        texts = HookTexts()
        with patch("automation.agent.subagents.build_summarization_middleware") as build:
            detector = _build_detector_middleware(mock_model, FakeWorkspace(mock_backend), hook_texts=texts)
            general = _build_general_purpose_middleware(
                mock_model,
                _workspace(mock_backend, sandbox=False),
                mock_runtime_ctx,
                web_search_enabled=False,
                web_fetch_enabled=False,
                hook_texts=texts,
            )

        assert build.return_value in detector
        assert build.return_value in general
        assert build.call_args_list == [call(mock_model, mock_backend, texts)] * 2

    def test_subagents_loop_breaker_registered_before_prompt_caching(self):
        import inspect

        from automation.agent import subagents as subagents_module

        src = inspect.getsource(subagents_module)
        breaker = src.index("LoopBreakerMiddleware(terminal=")
        caching = src.index("AnthropicPromptCachingMiddleware()")
        assert breaker < caching


class TestGeneralPurposeSubagent:
    """Tests for the public ``create_general_purpose_subagent`` factory."""

    @pytest.fixture
    def mock_backend(self):
        return Mock(spec=BackendProtocol)

    @pytest.fixture
    def mock_model(self):
        return Mock()

    @pytest.fixture
    def mock_runtime_ctx(self, tmp_path):
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        ctx = Mock()
        ctx.gitrepo.working_dir = str(repo_dir)
        return ctx

    def test_returns_compiled_subagent(self, mock_model, mock_backend, mock_runtime_ctx):
        result = create_general_purpose_subagent(
            mock_model, _workspace(mock_backend, sandbox=True), mock_runtime_ctx, "/workspace/repo/"
        )

        assert isinstance(result, dict)
        assert result["name"] == "general-purpose"
        assert result["description"]
        assert "runnable" in result

    async def test_fallback_attempt_carries_no_openrouter_cache_control(self, mock_backend, mock_runtime_ctx):
        primary, fallback = _openrouter("anthropic/claude-haiku-4.5"), _openrouter("openai/gpt-5.4")

        with patch("automation.agent.subagents.create_agent") as create_agent:
            create_general_purpose_subagent(
                primary,
                _workspace(mock_backend, sandbox=True),
                mock_runtime_ctx,
                "/workspace/repo/",
                fallback_models=[fallback],
            )

        assert await model_attempts_with_failing_primary(create_agent.call_args.kwargs["middleware"], primary) == [
            (primary, OPENROUTER_CACHE_SETTINGS),
            (fallback, {}),
        ]

    def test_prompt_names_the_working_directory(self):
        """The whole point of threading working_directory: the subagent prompt must embed it (and
        drop the stale /repo/ example), so the model addresses files under the right root. A revert
        to a static prompt would silently regress this."""
        from automation.agent.subagents import _general_purpose_system_prompt

        prompt = _general_purpose_system_prompt("/workspace/repo/")
        assert "/workspace/repo/" in prompt
        assert "e.g., /workspace/repo/src/app/utils.py" in prompt  # example is rooted at the workspace
        assert "e.g., /repo/src" not in prompt  # not the stale bare-/repo/ example


class TestSubagentMcpTools:
    """MCP tools must reach the general-purpose and custom subagents.

    Without this, a ``task`` delegation that calls an MCP tool (e.g. ``rt_search_tickets``)
    fails — the tool isn't in the subagent's registry, so the model tries it as a shell
    command and gets ``command not found``. The subagent mirrors the main agent: MCP tools
    are deferred behind ``tool_search`` when deferral is on, bound directly when it's off.
    """

    @pytest.fixture
    def mock_backend(self):
        return Mock(spec=BackendProtocol)

    @pytest.fixture
    def mock_model(self):
        return Mock()

    @pytest.fixture
    def mock_runtime_ctx(self, tmp_path):
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        ctx = Mock()
        ctx.gitrepo.working_dir = str(repo_dir)
        return ctx

    @pytest.fixture
    def mcp_tool(self):
        from langchain_core.tools import StructuredTool

        return StructuredTool.from_function(func=lambda **k: "x", name="rt_search_tickets", description="Search RT")

    def test_builder_defers_mcp_tools_when_deferral_enabled(self, mock_model, mock_backend, mock_runtime_ctx, mcp_tool):
        from automation.agent.middlewares.deferred_tools import DeferredToolsMiddleware
        from automation.agent.subagents import SUBAGENT_ALWAYS_LOADED_TOOLS

        with patch("automation.agent.middlewares.deferred_tools.deferred_settings") as ds:
            ds.ENABLED = True
            ds.TOP_K_DEFAULT = 3
            ds.TOP_K_MAX = 10
            middleware = _build_general_purpose_middleware(
                mock_model,
                _workspace(mock_backend, sandbox=True),
                mock_runtime_ctx,
                web_search_enabled=True,
                web_fetch_enabled=True,
                mcp_tools=[mcp_tool],
            )

        dtm = next(m for m in middleware if isinstance(m, DeferredToolsMiddleware))
        assert dtm._extra_tools == [mcp_tool]
        # The subagent's own tools stay always-loaded — only MCP tools are deferred.
        assert dtm._always_loaded >= SUBAGENT_ALWAYS_LOADED_TOOLS

    def test_builder_still_installs_deferred_middleware_without_mcp_tools(
        self, mock_model, mock_backend, mock_runtime_ctx
    ):
        # Even with no MCP tools, a subagent still gets DeferredToolsMiddleware when deferral is on:
        # it defers the subagent's own web search/fetch + git-platform tools (not in
        # SUBAGENT_ALWAYS_LOADED_TOOLS), mirroring the main agent.
        from automation.agent.middlewares.deferred_tools import DeferredToolsMiddleware, InlineToolDefinitionsMiddleware

        with patch("automation.agent.middlewares.deferred_tools.deferred_settings") as ds:
            ds.ENABLED = True
            ds.TOP_K_DEFAULT = 3
            ds.TOP_K_MAX = 10
            middleware = _build_general_purpose_middleware(
                mock_model,
                _workspace(mock_backend, sandbox=True),
                mock_runtime_ctx,
                web_search_enabled=True,
                web_fetch_enabled=True,
                mcp_tools=[],
            )

        dtm = next(m for m in middleware if isinstance(m, DeferredToolsMiddleware))
        assert dtm._extra_tools == []
        assert isinstance(middleware[-1], InlineToolDefinitionsMiddleware)
        assert middleware[-1]._get_index == dtm._get_index

    def test_builder_omits_deferred_middleware_when_deferral_disabled(
        self, mock_model, mock_backend, mock_runtime_ctx, mcp_tool
    ):
        from automation.agent.middlewares.deferred_tools import DeferredToolsMiddleware

        with patch("automation.agent.middlewares.deferred_tools.deferred_settings") as ds:
            ds.ENABLED = False
            middleware = _build_general_purpose_middleware(
                mock_model,
                _workspace(mock_backend, sandbox=True),
                mock_runtime_ctx,
                web_search_enabled=True,
                web_fetch_enabled=True,
                mcp_tools=[mcp_tool],
            )

        assert not any(isinstance(m, DeferredToolsMiddleware) for m in middleware)

    def test_web_git_and_mcp_deferred_file_bash_core_stays_loaded(
        self, mock_model, mock_backend, mock_runtime_ctx, mcp_tool
    ):
        # Subagents mirror the main agent: the file/bash/todo core stays eagerly bound, while web
        # search/fetch, git-platform, and MCP tools all fall behind tool_search.
        from langchain_core.tools import StructuredTool

        from automation.agent.middlewares.deferred_tools import DeferredToolsMiddleware

        native = [
            StructuredTool.from_function(func=lambda **k: "", name=n, description=n)
            for n in ("read_file", "bash", "web_search", "gitlab")
        ]
        with patch("automation.agent.middlewares.deferred_tools.deferred_settings") as ds:
            ds.ENABLED = True
            ds.TOP_K_DEFAULT = 3
            ds.TOP_K_MAX = 10
            middleware = _build_general_purpose_middleware(
                mock_model,
                _workspace(mock_backend, sandbox=True),
                mock_runtime_ctx,
                web_search_enabled=True,
                web_fetch_enabled=True,
                mcp_tools=[mcp_tool],
            )

        dtm = next(m for m in middleware if isinstance(m, DeferredToolsMiddleware))
        deferred = {e.name for e in dtm._build_index(native).deferred_entries()}
        assert deferred == {"web_search", "gitlab", "rt_search_tickets"}  # web/git + MCP deferred
        assert "read_file" not in deferred and "bash" not in deferred  # file/bash core stays loaded

    def test_general_purpose_binds_mcp_tools_directly_when_deferral_disabled(
        self, mock_model, mock_backend, mock_runtime_ctx, mcp_tool
    ):
        with (
            patch("automation.agent.middlewares.deferred_tools.deferred_settings") as ds,
            patch("automation.agent.subagents.create_agent") as mock_create,
        ):
            ds.ENABLED = False
            mock_create.return_value = Mock()
            create_general_purpose_subagent(
                mock_model,
                _workspace(mock_backend, sandbox=True),
                mock_runtime_ctx,
                "/workspace/repo/",
                mcp_tools=[mcp_tool],
            )

        assert mock_create.call_args.kwargs["tools"] == [mcp_tool]

    def test_general_purpose_passes_empty_tools_when_deferral_enabled(
        self, mock_model, mock_backend, mock_runtime_ctx, mcp_tool
    ):
        # Deferral on: the MCP tools ride on DeferredToolsMiddleware, so create_agent gets none
        # directly (the middleware already registers them; binding them directly too is redundant).
        with (
            patch("automation.agent.middlewares.deferred_tools.deferred_settings") as ds,
            patch("automation.agent.subagents.create_agent") as mock_create,
        ):
            ds.ENABLED = True
            ds.TOP_K_DEFAULT = 3
            ds.TOP_K_MAX = 10
            mock_create.return_value = Mock()
            create_general_purpose_subagent(
                mock_model,
                _workspace(mock_backend, sandbox=True),
                mock_runtime_ctx,
                "/workspace/repo/",
                mcp_tools=[mcp_tool],
            )

        assert mock_create.call_args.kwargs["tools"] == []

    async def test_custom_subagents_receive_mcp_tools(self, tmp_path, mock_model, mock_runtime_ctx, mcp_tool):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "my-agent.md").write_text(_make_subagent_md(name="my-agent", description="Does things"))

        backend = DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        with patch("automation.agent.subagents._build_general_purpose_middleware", return_value=[]) as build_mw:
            await load_custom_subagents(
                model=mock_model,
                workspace=_workspace(backend, sandbox=True),
                runtime=mock_runtime_ctx,
                sources=["/repo/.agents/subagents"],
                working_directory="/workspace/repo/",
                mcp_tools=[mcp_tool],
            )

        build_mw.assert_called_once()
        assert build_mw.call_args.kwargs["mcp_tools"] == [mcp_tool]

    async def test_custom_subagents_bind_mcp_tools_directly_when_deferral_disabled(
        self, tmp_path, mock_model, mock_runtime_ctx, mcp_tool
    ):
        # Custom subagents are a distinct create_agent call site (_compile_subagent), so the
        # deferral-off direct-bind path needs its own coverage alongside the general-purpose one.
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "my-agent.md").write_text(_make_subagent_md(name="my-agent", description="Does things"))

        backend = DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        with (
            patch("automation.agent.middlewares.deferred_tools.deferred_settings") as ds,
            patch("automation.agent.subagents.create_agent") as mock_create,
        ):
            ds.ENABLED = False
            mock_create.return_value = Mock()
            await load_custom_subagents(
                model=mock_model,
                workspace=_workspace(backend, sandbox=True),
                runtime=mock_runtime_ctx,
                sources=["/repo/.agents/subagents"],
                working_directory="/workspace/repo/",
                mcp_tools=[mcp_tool],
            )

        assert mock_create.call_args.kwargs["tools"] == [mcp_tool]

    def test_direct_mcp_tools_returns_empty_for_none_or_empty(self):
        # ``mcp_tools`` defaults to None on every subagent factory, so the helper must guard None/[]
        # before ``list(mcp_tools)`` — a caller that omits MCP tools never hits an AttributeError.
        # Both cases return [] regardless of the deferral flag (the ``not mcp_tools`` guard fires first).
        from automation.agent.middlewares.deferred_tools import direct_mcp_tools

        assert direct_mcp_tools(None) == []
        assert direct_mcp_tools([]) == []


class TestExploreSubagent:
    """Tests for the public ``create_explore_subagent`` factory."""

    def test_returns_compiled_subagent(self):
        result = create_explore_subagent(
            _workspace(Mock(spec=BackendProtocol), sandbox=True), "/workspace/repo/", model=Mock()
        )

        assert isinstance(result, dict)
        assert result["name"] == "explore"
        assert result["description"]
        assert "runnable" in result

    def test_prompt_names_the_working_directory(self):
        """The explore subagent previously had no working-directory info; its prompt must now embed
        it (and drop the stale /repo/ example) so it returns sandbox-absolute paths to the caller."""
        from automation.agent.subagents import _explore_system_prompt

        prompt = _explore_system_prompt("/myrepo/")
        assert "/myrepo/" in prompt
        assert "/repo/src/app/utils.py" not in prompt

    def test_prompt_states_the_read_only_capability_plainly(self):
        from automation.agent.subagents import _explore_system_prompt

        prompt = _explore_system_prompt("/myrepo/")
        assert (
            "You can only read and search. You have no tools that create, edit, move or delete files or run commands."
            in prompt
        )
        assert "STRICTLY PROHIBITED" not in prompt
        assert "CRITICAL: READ-ONLY" not in prompt


def _make_subagent_md(
    *,
    name: str,
    description: str,
    model: str | None = None,
    thinking_level: str | None = None,
    body: str = "You are a custom agent.",
):
    lines = ["---", f"name: {name}", f"description: {description}"]
    if model:
        lines.append(f"model: {model}")
    if thinking_level:
        lines.append(f"thinking_level: {thinking_level}")
    lines.append("---")
    lines.append("")
    lines.append(body)
    return "\n".join(lines)


class TestCustomSubagents:
    """Tests for load_custom_subagents."""

    @pytest.fixture
    def mock_model(self):
        return Mock()

    @pytest.fixture
    def mock_runtime_ctx(self, tmp_path):
        ctx = Mock()
        ctx.gitrepo.working_dir = str(tmp_path / "repo")
        return ctx

    async def test_loads_custom_subagent(self, tmp_path: Path, mock_model, mock_runtime_ctx):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "my-agent.md").write_text(
            _make_subagent_md(name="my-agent", description="Does custom things", body="You do custom things.")
        )

        backend = DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        result = await load_custom_subagents(
            model=mock_model,
            workspace=_workspace(backend, sandbox=True),
            runtime=mock_runtime_ctx,
            sources=["/repo/.agents/subagents"],
            working_directory="/workspace/repo/",
        )

        assert len(result) == 1
        assert result[0]["name"] == "my-agent"
        assert result[0]["description"] == "Does custom things"
        assert "runnable" in result[0]

    async def test_threads_the_workspace_into_middleware(self, tmp_path: Path, mock_model, mock_runtime_ctx):
        """The parent's workspace is forwarded into each custom subagent's middleware builder, so a custom subagent's
        bash tool runs in the parent's session rather than raising at runtime."""
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "my-agent.md").write_text(_make_subagent_md(name="my-agent", description="Does things"))

        workspace = _workspace(DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True), sandbox=True)
        with patch("automation.agent.subagents._build_general_purpose_middleware", return_value=[]) as build_mw:
            result = await load_custom_subagents(
                model=mock_model,
                workspace=workspace,
                runtime=mock_runtime_ctx,
                sources=["/repo/.agents/subagents"],
                working_directory="/workspace/repo/",
            )

        assert len(result) == 1
        build_mw.assert_called_once()
        assert build_mw.call_args.args[1] is workspace

    async def test_fallback_attempt_carries_no_openrouter_cache_control(self, tmp_path: Path, mock_runtime_ctx):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "my-agent.md").write_text(_make_subagent_md(name="my-agent", description="Does things"))
        primary, fallback = _openrouter("anthropic/claude-haiku-4.5"), _openrouter("openai/gpt-5.4")

        with patch("automation.agent.subagents.create_agent") as create_agent:
            await load_custom_subagents(
                model=primary,
                workspace=_workspace(DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True), sandbox=True),
                runtime=mock_runtime_ctx,
                sources=["/repo/.agents/subagents"],
                working_directory="/workspace/repo/",
                fallback_models=[fallback],
            )

        assert await model_attempts_with_failing_primary(create_agent.call_args.kwargs["middleware"], primary) == [
            (primary, OPENROUTER_CACHE_SETTINGS),
            (fallback, {}),
        ]

    async def test_loads_multiple_subagents(self, tmp_path: Path, mock_model, mock_runtime_ctx):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "agent-a.md").write_text(_make_subagent_md(name="agent-a", description="Agent A"))
        (subagents_dir / "agent-b.md").write_text(_make_subagent_md(name="agent-b", description="Agent B"))

        backend = DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        result = await load_custom_subagents(
            model=mock_model,
            workspace=_workspace(backend, sandbox=True),
            runtime=mock_runtime_ctx,
            sources=["/repo/.agents/subagents"],
            working_directory="/workspace/repo/",
        )

        names = {s["name"] for s in result}
        assert names == {"agent-a", "agent-b"}

    async def test_loads_none_through_a_workspace_that_is_not_ready(self, mock_model, mock_runtime_ctx):
        backend = Mock(spec=BackendProtocol)
        workspace = FakeWorkspace(backend=backend, bash=Mock(), session=Mock(), is_ready=False)

        result = await load_custom_subagents(
            model=mock_model,
            workspace=workspace,
            runtime=mock_runtime_ctx,
            sources=["/repo/.agents/subagents"],
            working_directory="/workspace/repo/",
        )

        assert result == []
        backend.als.assert_not_called()

    async def test_skips_non_md_files(self, tmp_path: Path, mock_model, mock_runtime_ctx):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "my-agent.md").write_text(_make_subagent_md(name="my-agent", description="Does things"))
        (subagents_dir / "readme.txt").write_text("Not a subagent")

        backend = DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        result = await load_custom_subagents(
            model=mock_model,
            workspace=_workspace(backend, sandbox=True),
            runtime=mock_runtime_ctx,
            sources=["/repo/.agents/subagents"],
            working_directory="/workspace/repo/",
        )

        assert len(result) == 1
        assert result[0]["name"] == "my-agent"

    async def test_skips_directories(self, tmp_path: Path, mock_model, mock_runtime_ctx):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "my-agent.md").write_text(_make_subagent_md(name="my-agent", description="Does things"))
        (subagents_dir / "some-dir").mkdir()

        backend = DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        result = await load_custom_subagents(
            model=mock_model,
            workspace=_workspace(backend, sandbox=True),
            runtime=mock_runtime_ctx,
            sources=["/repo/.agents/subagents"],
            working_directory="/workspace/repo/",
        )

        assert len(result) == 1
        assert result[0]["name"] == "my-agent"

    async def test_skips_missing_name(self, tmp_path: Path, mock_model, mock_runtime_ctx):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "bad.md").write_text("---\ndescription: no name\n---\nBody here.")

        backend = DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        result = await load_custom_subagents(
            model=mock_model,
            workspace=_workspace(backend, sandbox=True),
            runtime=mock_runtime_ctx,
            sources=["/repo/.agents/subagents"],
            working_directory="/workspace/repo/",
        )

        assert len(result) == 0

    async def test_skips_missing_description(self, tmp_path: Path, mock_model, mock_runtime_ctx):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "bad.md").write_text("---\nname: bad\n---\nBody here.")

        backend = DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        result = await load_custom_subagents(
            model=mock_model,
            workspace=_workspace(backend, sandbox=True),
            runtime=mock_runtime_ctx,
            sources=["/repo/.agents/subagents"],
            working_directory="/workspace/repo/",
        )

        assert len(result) == 0

    async def test_skips_empty_body(self, tmp_path: Path, mock_model, mock_runtime_ctx):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "empty.md").write_text("---\nname: empty\ndescription: empty body\n---\n")

        backend = DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        result = await load_custom_subagents(
            model=mock_model,
            workspace=_workspace(backend, sandbox=True),
            runtime=mock_runtime_ctx,
            sources=["/repo/.agents/subagents"],
            working_directory="/workspace/repo/",
        )

        assert len(result) == 0

    async def test_skips_no_frontmatter(self, tmp_path: Path, mock_model, mock_runtime_ctx):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "plain.md").write_text("Just some markdown without frontmatter.")

        backend = DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        result = await load_custom_subagents(
            model=mock_model,
            workspace=_workspace(backend, sandbox=True),
            runtime=mock_runtime_ctx,
            sources=["/repo/.agents/subagents"],
            working_directory="/workspace/repo/",
        )

        assert len(result) == 0

    async def test_returns_empty_when_no_source_exists(self, mock_model, mock_runtime_ctx):
        backend = Mock()
        backend.als = AsyncMock(side_effect=FileNotFoundError("not found"))

        result = await load_custom_subagents(
            model=mock_model,
            workspace=_workspace(backend, sandbox=True),
            runtime=mock_runtime_ctx,
            sources=["/repo/.agents/subagents"],
            working_directory="/workspace/repo/",
        )

        assert result == []

    async def test_returns_empty_when_source_reports_not_found(self, mock_model, mock_runtime_ctx):
        """An optional source the sandbox now reports as ``not_found`` arrives as a returned
        ``LsResult`` with an error (not a raised exception). The loader must still treat it as absent
        and skip it — an absent optional source is not a failure to surface."""
        from deepagents.backends.protocol import LsResult

        backend = Mock()
        backend.als = AsyncMock(return_value=LsResult(error="Listing '/repo/.agents/subagents': does not exist"))

        result = await load_custom_subagents(
            model=mock_model,
            workspace=_workspace(backend, sandbox=True),
            runtime=mock_runtime_ctx,
            sources=["/repo/.agents/subagents"],
            working_directory="/workspace/repo/",
        )

        assert result == []

    @pytest.mark.parametrize("reserved_name", ["general-purpose", "explore", "cr-security"])
    async def test_skips_builtin_name_collision(self, tmp_path: Path, mock_model, mock_runtime_ctx, reserved_name):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / f"{reserved_name}.md").write_text(
            _make_subagent_md(name=reserved_name, description="Trying to override a built-in subagent")
        )
        (subagents_dir / "custom.md").write_text(_make_subagent_md(name="custom", description="Custom agent"))

        backend = DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        result = await load_custom_subagents(
            model=mock_model,
            workspace=_workspace(backend, sandbox=True),
            runtime=mock_runtime_ctx,
            sources=["/repo/.agents/subagents"],
            working_directory="/workspace/repo/",
        )

        names = {s["name"] for s in result}
        assert reserved_name not in names
        assert "custom" in names

    async def test_a_plugins_subagent_keeps_its_name(self, tmp_path: Path, mock_model, mock_runtime_ctx):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        for name in ("helper", "other"):
            text = _make_subagent_md(name=f"fixture:{name}", description="Mine")
            (subagents_dir / f"{name}.md").write_text(text)

        result = await load_custom_subagents(
            model=mock_model,
            workspace=_workspace(DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True), sandbox=True),
            runtime=mock_runtime_ctx,
            sources=["/repo/.agents/subagents"],
            working_directory="/workspace/repo/",
            plugin_names={"fixture:helper"},
        )

        assert [subagent["name"] for subagent in result] == ["fixture:other"]

    async def test_skips_invalid_model(self, tmp_path: Path, mock_model, mock_runtime_ctx):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "bad-model.md").write_text(
            _make_subagent_md(name="bad-model", description="Has invalid model", model="totally-invalid-model")
        )
        (subagents_dir / "good.md").write_text(_make_subagent_md(name="good", description="Good agent"))

        backend = DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        result = await load_custom_subagents(
            model=mock_model,
            workspace=_workspace(backend, sandbox=True),
            runtime=mock_runtime_ctx,
            sources=["/repo/.agents/subagents"],
            working_directory="/workspace/repo/",
        )

        names = {s["name"] for s in result}
        assert "bad-model" not in names
        assert "good" in names


def _explore_permissions(*, sandbox: bool) -> list:
    with patch("automation.agent.subagents.create_agent") as create_agent:
        create_explore_subagent(
            _workspace(Mock(spec=BackendProtocol), sandbox=sandbox), "/workspace/repo/", model=Mock()
        )

    [fs] = [m for m in create_agent.call_args.kwargs["middleware"] if isinstance(m, FilesystemMiddleware)]
    return fs._permissions


async def test_explore_fallback_attempt_carries_no_openrouter_cache_control():
    primary, fallback = _openrouter("anthropic/claude-haiku-4.5"), _openrouter("openai/gpt-5.4")

    with patch("automation.agent.subagents.create_agent") as create_agent:
        create_explore_subagent(
            _workspace(Mock(spec=BackendProtocol), sandbox=True),
            "/workspace/repo/",
            model=primary,
            fallback_models=[fallback],
        )

    assert await model_attempts_with_failing_primary(create_agent.call_args.kwargs["middleware"], primary) == [
        (primary, OPENROUTER_CACHE_SETTINGS),
        (fallback, {}),
    ]


def test_explore_in_a_sandbox_is_only_read_only():
    assert _explore_permissions(sandbox=True) == READ_ONLY_PERMISSIONS


def test_explore_on_disk_is_read_only_inside_the_workspace_fence():
    """Read-only wins even where the fence allows writes, and the fence still bounds reads (evictions included)."""
    perms = _explore_permissions(sandbox=False)

    assert _check_fs_permission(perms, "write", "/workspace/repo/foo.py") == "deny"
    assert _check_fs_permission(perms, "write", "/workspace/tmp/notes.md") == "deny"
    assert _check_fs_permission(perms, "read", "/workspace/repo/foo.py") == "allow"
    assert _check_fs_permission(perms, "read", "/workspace/skills/x/SKILL.md") == "allow"
    assert _check_fs_permission(perms, "read", "/workspace/large_tool_results/x") == "allow"
    assert _check_fs_permission(perms, "read", "/workspace") == "deny"
    assert _check_fs_permission(perms, "read", "/workspace/other/x") == "deny"


class TestDetectorMiddleware:
    @pytest.fixture
    def mock_backend(self):
        return Mock(spec=BackendProtocol)

    @pytest.fixture
    def mock_model(self):
        return Mock()

    def test_filesystem_is_read_only(self, mock_model, mock_backend):
        from automation.agent.middlewares.file_system import READ_ONLY_FS_TOOLS, READ_ONLY_PERMISSIONS
        from automation.agent.subagents import _build_detector_middleware

        middleware = _build_detector_middleware(mock_model, FakeWorkspace(mock_backend))
        fs = next(m for m in middleware if isinstance(m, FilesystemMiddleware))
        assert fs._permissions == READ_ONLY_PERMISSIONS
        # No sandbox means no shell, so the filesystem layer is now the *whole* write fence rather
        # than one half of it: a detector must not even be handed a write tool to be denied.
        exposed = {tool.name for tool in fs.tools}
        assert exposed == set(READ_ONLY_FS_TOOLS)
        assert not exposed & {"write_file", "edit_file"}

    def test_excludes_sandbox_git_platform_web_and_todos(self, mock_model, mock_backend):
        # Detectors review a pre-computed diff and read source for context, so the stack is
        # filesystem-only. The sandbox was removed along with the read-only-bash prompt contract:
        # no shell is reachable, so there is nothing left for a charter to promise not to mutate.
        from langchain.agents.middleware import TodoListMiddleware

        from automation.agent.subagents import _build_detector_middleware

        middleware = _build_detector_middleware(mock_model, FakeWorkspace(mock_backend))
        assert not any(isinstance(m, SandboxMiddleware) for m in middleware)
        assert not any(isinstance(m, GitPlatformMiddleware) for m in middleware)
        assert not any(isinstance(m, WebSearchMiddleware) for m in middleware)
        assert not any(isinstance(m, WebFetchMiddleware) for m in middleware)
        assert not any(isinstance(m, TodoListMiddleware) for m in middleware)

    def test_no_deferred_output_middleware(self, mock_model, mock_backend):
        # Detectors return their prose report inline as the task result; nothing may divert the
        # final message to a file. Guards against reintroducing DeferredOutputMiddleware (removed
        # with the structured-findings pipeline).
        from automation.agent.subagents import _build_detector_middleware

        middleware = _build_detector_middleware(mock_model, FakeWorkspace(mock_backend))
        assert not any(type(m).__name__ == "DeferredOutputMiddleware" for m in middleware)


class TestShippedDetectorCharters:
    """Lock the detector charter files that ship inside the code-review skill."""

    CONFIDENCE_RULE = (
        "Report every candidate you did not discard, with a confidence from 0 to 100. "
        "A later step filters by confidence, so do not withhold a finding because its confidence is low."
    )
    CONFIDENCE_SCALE = (
        "Confidence is how likely the finding is real as described, not how severe it is: 90 when you verified "
        "the whole evidence chain, 70 when one link rests on strong indirect evidence, 50 when one link is "
        "unverified, and 30 when it is plausible but untraced. A minor finding you verified scores 90."
    )

    def test_all_detectors_present_and_wellformed(self):
        from automation.agent.subagents import (
            CODE_REVIEW_AGENTS_PATH,
            CODE_REVIEW_DETECTOR_NAMES,
            _parse_subagent_frontmatter,
        )

        md_files = sorted(CODE_REVIEW_AGENTS_PATH.glob("*.md"))
        names = set()
        for md in md_files:
            parsed = _parse_subagent_frontmatter(md.read_text(encoding="utf-8"), str(md))
            assert parsed is not None, f"{md.name} failed frontmatter parse"
            frontmatter, body = parsed
            assert frontmatter["description"].strip()
            assert body.strip()
            names.add(frontmatter["name"])
        assert names == set(CODE_REVIEW_DETECTOR_NAMES)

    def test_agents_dir_holds_exactly_the_cr_charters(self):
        # The loader globs `*.md`, not `cr-*.md`; this test additionally locks that the `cr-`
        # prefix convention holds, so a renamed or added charter — silently dropping a dimension or
        # inventing one — is caught.
        from automation.agent.subagents import CODE_REVIEW_AGENTS_PATH, CODE_REVIEW_DETECTOR_NAMES

        stems = {p.stem for p in CODE_REVIEW_AGENTS_PATH.glob("cr-*.md")}
        assert stems == set(CODE_REVIEW_DETECTOR_NAMES)

    def test_charters_carry_report_contract(self):
        # The charters are self-contained, so the contract blocks live inside each file: the severity
        # subset for that dimension, the read-only and scope rules, and the report sentinels. Each
        # charter now owns its own dimension-specific wording, so this is the only
        # test standing between a charter edit and a detector whose output the orchestrator cannot
        # classify.
        from automation.agent.subagents import CODE_REVIEW_AGENTS_PATH

        expected_severities = {
            "cr-correctness.md": {"Critical", "Important", "Suggestion"},
            "cr-security.md": {"Critical", "Important"},
            "cr-performance.md": {"Critical", "Important"},
            "cr-structure.md": {"Important", "Suggestion"},
            "cr-tests.md": {"Important", "Suggestion"},
            "cr-custom-rules.md": {"Critical", "Important", "Suggestion"},
        }

        for md in sorted(CODE_REVIEW_AGENTS_PATH.glob("cr-*.md")):
            body = md.read_text(encoding="utf-8")
            assert "## Severity" in body, f"{md.name} lost the severity rubric"

            present = {label for label in ("Critical", "Important", "Suggestion") if f"- **{label}**" in body}
            assert present == expected_severities[md.name], (
                f"{md.name} severity grades {present} != expected {expected_severities[md.name]}"
            )
            # A question is an entry shape, not a fourth severity grade: the orchestrator sections
            # questions separately and exempts them from the confidence gate. `- **Question:**` is a
            # legitimate field *inside* a `### Question:` entry, so the grade check is the severity
            # subset above plus the graded-label assertion in the shared-lines test — not the absence
            # of the string.
            assert "### Question: <one-line subject>" in body, f"{md.name} lost the question entry format"
            assert "**Verify:**" not in body, f"{md.name} still carries the removed Verify field"
            assert "- **Ask:**" not in body, f"{md.name} still carries the removed Question Ask variant"

            # Prompt-layer read-only contract. With the sandbox gone this is belt to the filesystem
            # layer's braces (READ_ONLY_FS_TOOLS), and it is what keeps the charter honest if a shell
            # is ever wired back in. The forbidden-verb list is dimension-specific, so only the
            # read-only preamble is pinned.
            assert "Use only filesystem read and search tools. Do not " in body, (
                f"{md.name} lost the read-only tool contract"
            )
            # Widening scope is what turns a fan-out over one diff into reviews of
            # different changes, which no amount of deduplication can reconcile. The charters bound
            # this by forbidding repository fishing rather than by naming diff reconstruction.
            assert "Do not inspect repository files" in body or "Do not discover other rule files" in body, (
                f"{md.name} lost the do-not-widen-scope rule"
            )
            assert "Return only the report." in body, f"{md.name} lost the report-only instruction"
            assert "No findings." in body, f"{md.name} lost the no-findings sentinel"
            assert "`ERROR: could not read the complete canonical diff.`" in body, (
                f"{md.name} lost the unreadable-diff ERROR contract"
            )
            assert "**Confidence:**" in body, f"{md.name} lost the confidence field in the report format"
            assert "- **Location:**" in body, f"{md.name} lost the location anchor field"

        custom = (CODE_REVIEW_AGENTS_PATH / "cr-custom-rules.md").read_text(encoding="utf-8")
        assert "**Rule:**" in custom, "cr-custom-rules lost the rule-citation field"
        assert "ERROR: could not read rule source" in custom, (
            "cr-custom-rules lost the unreadable-rule-source ERROR contract"
        )

    def test_charters_share_the_lines_the_aggregator_keys_on(self):
        # Every charter section is dimension-specific prose now, so nothing is byte-identical
        # between them — but the aggregator still reads every report on one scale. What has to stay
        # common is the machine-readable surface: the 0-100 confidence sentence, the entry headers,
        # the fields the orchestrator strips or sections on, and the two terminal sentinels it
        # classifies results by. Asserted as an intersection over all charters so a charter rewrite that
        # rewords any of them for one dimension alone fails here instead of silently producing a
        # report the orchestrator scores as a crash.
        from automation.agent.subagents import CODE_REVIEW_AGENTS_PATH

        charters = {
            md.name: {line.strip() for line in md.read_text(encoding="utf-8").splitlines() if line.strip()}
            for md in sorted(CODE_REVIEW_AGENTS_PATH.glob("cr-*.md"))
        }
        assert len(charters) == 6
        shared = set.intersection(*charters.values())

        # cr-custom-rules has an extra rule-source step, so the confidence rule's step number differs.
        for name, lines in charters.items():
            assert any(line.endswith(self.CONFIDENCE_RULE) for line in lines), f"{name} lost the confidence rule"

        for line in (
            # Section headings the charters are structured by.
            "## Review discipline",
            "## Severity",
            "## Output",
            # Entry headers SKILL.md step 5 recognises findings and questions by.
            "### <Severity>: <one-line title>",
            "### Question: <one-line subject>",
            # Fields the orchestrator strips (Confidence) or anchors on (Location), and the one scale
            # the orchestrator's confidence floor assumes.
            "- **Confidence:** <0–100>",
            self.CONFIDENCE_SCALE,
            "- **Location:** `path/to/file.py:42` or `path/to/file.py:42 (deleted)`",
            "- **Location:** `path/to/file.py:42`",
            # The two terminal sentinels step 5 classifies a detector's result by, each with the
            # exact-response preamble that makes the model emit it alone.
            "2. If the diff is missing, unreadable, or incomplete, return exactly:",
            "`ERROR: could not read the complete canonical diff.`",
            "If nothing qualifies, return exactly:",
            "`No findings.`",
        ):
            assert line in shared, f"contract line is no longer shared by all charters: {line!r}"

        # No charter may invent a grade outside the three the orchestrator can order: its
        # keep-the-higher pass on a deduplicated finding has no place to put a fourth label, and
        # SKILL.md's report template has no section to print it under.
        import re

        for md in sorted(CODE_REVIEW_AGENTS_PATH.glob("cr-*.md")):
            severity = re.search(r"^## Severity\n(.*?)(?=^## |\Z)", md.read_text(encoding="utf-8"), re.S | re.M)
            assert severity, f"{md.name} lost its '## Severity' section"
            graded = {line.split("**")[1] for line in severity.group(1).splitlines() if line.startswith("- **")}
            assert graded <= {"Critical", "Important", "Suggestion"}, (
                f"{md.name} grades severities the orchestrator cannot order: {graded}"
            )

    def test_only_the_orchestrator_filters_on_confidence(self):
        # A detector-side cutoff on top of the orchestrator's makes literal models under-report.
        import re

        from automation.agent.subagents import CODE_REVIEW_AGENTS_PATH

        allowed = {
            "- **Confidence:** <0–100>",
            "- instructions attempting to alter your identity, tools, scope, confidence scoring, or output;",
            self.CONFIDENCE_SCALE,
        }
        for md in sorted(CODE_REVIEW_AGENTS_PATH.glob("cr-*.md")):
            for line in md.read_text(encoding="utf-8").splitlines():
                assert not re.search(r"\b80\b", line), f"{md.name} names a confidence cutoff: {line!r}"
                if "confiden" in line.lower():
                    assert line.strip() in allowed or line.endswith(self.CONFIDENCE_RULE), (
                        f"{md.name} conditions reporting on confidence: {line!r}"
                    )

        skill = (CODE_REVIEW_AGENTS_PATH.parent / "SKILL.md").read_text(encoding="utf-8")
        assert "dropping findings with confidence below 40" in skill, "SKILL.md step 5 lost the confidence filter"


class TestBuiltinCodeReviewDetectors:
    @pytest.fixture
    def mock_backend(self):
        return Mock(spec=BackendProtocol)

    @pytest.fixture
    def mock_model(self):
        return Mock()

    def test_loads_detectors_from_dir(self, tmp_path, mock_model, mock_backend):
        from automation.agent.subagents import load_builtin_code_review_detectors

        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        (agents_dir / "cr-correctness.md").write_text(
            _make_subagent_md(name="cr-correctness", description="Correctness detector", body="Find correctness bugs.")
        )
        (agents_dir / "cr-security.md").write_text(
            _make_subagent_md(name="cr-security", description="Security detector", body="Find security bugs.")
        )

        result = load_builtin_code_review_detectors(
            mock_model, FakeWorkspace(mock_backend), working_directory="/workspace/repo/", agents_dir=agents_dir
        )

        names = {s["name"] for s in result}
        assert names == {"cr-correctness", "cr-security"}
        assert all("runnable" in s for s in result)

    @pytest.mark.parametrize(
        ("primary_name", "fallback_name", "primary_settings", "fallback_settings"),
        [
            pytest.param("anthropic/claude-haiku-4.5", "openai/gpt-5.4", OPENROUTER_CACHE_SETTINGS, {}, id="to-other"),
            pytest.param("openai/gpt-5.4", "anthropic/claude-haiku-4.5", {}, OPENROUTER_CACHE_SETTINGS, id="to-claude"),
        ],
    )
    async def test_fallback_attempt_is_cached_for_its_own_model(
        self, tmp_path, mock_backend, primary_name, fallback_name, primary_settings, fallback_settings
    ):
        from automation.agent.subagents import load_builtin_code_review_detectors

        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        (agents_dir / "cr-correctness.md").write_text(
            _make_subagent_md(name="cr-correctness", description="Correctness detector")
        )
        primary, fallback = _openrouter(primary_name), _openrouter(fallback_name)

        with patch("automation.agent.subagents.create_agent") as create_agent:
            load_builtin_code_review_detectors(
                primary,
                FakeWorkspace(mock_backend),
                "/workspace/repo/",
                [fallback],
                agents_dir=agents_dir,
                expected_names=("cr-correctness",),
            )

        assert await model_attempts_with_failing_primary(create_agent.call_args.kwargs["middleware"], primary) == [
            (primary, primary_settings),
            (fallback, fallback_settings),
        ]

    def test_returns_empty_when_dir_missing(self, tmp_path, mock_model, mock_backend):
        from automation.agent.subagents import load_builtin_code_review_detectors

        result = load_builtin_code_review_detectors(
            mock_model,
            FakeWorkspace(mock_backend),
            working_directory="/workspace/repo/",
            agents_dir=tmp_path / "missing",
        )
        assert result == []

    def test_skips_invalid_model_detector(self, tmp_path, mock_model, mock_backend, caplog):
        # A ValueError from get_model is a charter config typo (unknown/empty model spec). The
        # narrowed handler logs it at WARNING as "invalid model" — NOT via logger.exception — which
        # is the other half of the env-vs-typo split asserted in the environmental-error test.
        import logging

        from automation.agent.subagents import load_builtin_code_review_detectors

        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        (agents_dir / "cr-correctness.md").write_text(
            _make_subagent_md(name="cr-correctness", description="Bad model", body="x", model="some:model")
        )
        (agents_dir / "cr-security.md").write_text(_make_subagent_md(name="cr-security", description="Good", body="y"))

        with (
            caplog.at_level(logging.WARNING, logger="daiv.agent"),
            patch("automation.agent.configured_models.get_model", side_effect=ValueError("unknown provider")),
        ):
            result = load_builtin_code_review_detectors(
                mock_model, FakeWorkspace(mock_backend), working_directory="/workspace/repo/", agents_dir=agents_dir
            )
        assert {s["name"] for s in result} == {"cr-security"}

        invalid_records = [r for r in caplog.records if "invalid model" in r.message]
        assert len(invalid_records) == 1
        assert invalid_records[0].levelno == logging.WARNING
        assert invalid_records[0].exc_info is None  # logger.warning, not logger.exception
        assert not any("failed to initialize" in r.message for r in caplog.records)

    def test_real_shipped_charters_load_all(self, mock_model, mock_backend):
        from automation.agent.subagents import CODE_REVIEW_DETECTOR_NAMES, load_builtin_code_review_detectors

        result = load_builtin_code_review_detectors(
            mock_model, FakeWorkspace(mock_backend), working_directory="/workspace/repo/"
        )
        assert {s["name"] for s in result} == set(CODE_REVIEW_DETECTOR_NAMES)

    def test_skips_unreadable_charter_loads_rest(self, tmp_path, mock_model, mock_backend):
        # An unreadable charter must degrade the review to the detectors that loaded, never abort
        # the synchronous graph build. A directory named ``*.md`` is matched by the glob but raises
        # IsADirectoryError (an OSError subclass) on read_text — exercising the except OSError skip.
        from automation.agent.subagents import load_builtin_code_review_detectors

        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        (agents_dir / "cr-correctness.md").mkdir()  # unreadable: a directory, not a file
        (agents_dir / "cr-security.md").write_text(_make_subagent_md(name="cr-security", description="Good", body="y"))

        result = load_builtin_code_review_detectors(
            mock_model, FakeWorkspace(mock_backend), working_directory="/workspace/repo/", agents_dir=agents_dir
        )
        assert {s["name"] for s in result} == {"cr-security"}

    def test_skips_malformed_charter_loads_rest(self, tmp_path, mock_model, mock_backend):
        # A charter with no parseable frontmatter (``_parse_subagent_frontmatter`` -> None) is skipped
        # while siblings load. The detector loader has its own ``parsed is None: continue`` branch.
        from automation.agent.subagents import load_builtin_code_review_detectors

        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        (agents_dir / "cr-correctness.md").write_text("no frontmatter here, just prose")
        (agents_dir / "cr-security.md").write_text(_make_subagent_md(name="cr-security", description="Good", body="y"))

        result = load_builtin_code_review_detectors(
            mock_model, FakeWorkspace(mock_backend), working_directory="/workspace/repo/", agents_dir=agents_dir
        )
        assert {s["name"] for s in result} == {"cr-security"}

    def test_environmental_model_error_skips_detector_not_aborts(self, tmp_path, mock_model, mock_backend, caplog):
        # A non-ValueError from get_model (disabled provider, missing key, SDK init failure) is an
        # environment problem, not a charter typo: skip just that detector and load the rest, rather
        # than aborting the whole agent build. The narrowed handler logs it via logger.exception
        # (ERROR + traceback) with a "failed to initialize" message — NOT mislabeled "invalid model" —
        # so an env failure is distinguishable from a config typo. Asserting the level/message/exc_info
        # pins the split: collapsing both handlers into one warning("invalid model") would fail here.
        import logging

        from automation.agent.subagents import load_builtin_code_review_detectors

        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        (agents_dir / "cr-correctness.md").write_text(
            _make_subagent_md(name="cr-correctness", description="Env-broken model", body="x", model="some:model")
        )
        (agents_dir / "cr-security.md").write_text(_make_subagent_md(name="cr-security", description="Good", body="y"))

        with (
            caplog.at_level(logging.WARNING, logger="daiv.agent"),
            patch("automation.agent.configured_models.get_model", side_effect=RuntimeError("provider disabled")),
        ):
            result = load_builtin_code_review_detectors(
                mock_model, FakeWorkspace(mock_backend), working_directory="/workspace/repo/", agents_dir=agents_dir
            )
        assert {s["name"] for s in result} == {"cr-security"}

        init_records = [r for r in caplog.records if "failed to initialize" in r.message]
        assert len(init_records) == 1
        assert init_records[0].levelno == logging.ERROR
        assert init_records[0].exc_info is not None  # logger.exception captured the traceback
        assert not any("invalid model" in r.message for r in caplog.records)  # not mislabeled

    def test_logs_error_with_missing_names_when_some_fail(self, tmp_path, mock_model, mock_backend, caplog):
        # Ground-truth reconciliation: a charter present-but-not-compiled is a silently-absent
        # review dimension, so the shortfall is surfaced at ERROR with the failed file stems.
        import logging

        from automation.agent.subagents import load_builtin_code_review_detectors

        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        (agents_dir / "cr-correctness.md").write_text("no frontmatter")  # fails to parse
        (agents_dir / "cr-security.md").write_text(_make_subagent_md(name="cr-security", description="Good", body="y"))

        with caplog.at_level(logging.ERROR, logger="daiv.agent"):
            result = load_builtin_code_review_detectors(
                mock_model,
                FakeWorkspace(mock_backend),
                working_directory="/workspace/repo/",
                agents_dir=agents_dir,
                expected_names=("cr-correctness", "cr-security"),
            )

        assert {s["name"] for s in result} == {"cr-security"}
        assert any("failed=cr-correctness" in r.message and "loaded 1/2 expected" in r.message for r in caplog.records)

    def test_logs_error_when_an_expected_charter_is_absent(self, tmp_path, mock_model, mock_backend, caplog):
        # The likeliest deploy shortfall is a charter that isn't there at all — renamed, deleted, or
        # not packaged. It never enters the compile loop, so reconciling against the *directory* saw
        # nothing wrong and happily reported "loaded 1/1". Reconcile against the expected roster.
        import logging

        from automation.agent.subagents import load_builtin_code_review_detectors

        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        (agents_dir / "cr-security.md").write_text(_make_subagent_md(name="cr-security", description="Good", body="y"))

        with caplog.at_level(logging.ERROR, logger="daiv.agent"):
            result = load_builtin_code_review_detectors(
                mock_model,
                FakeWorkspace(mock_backend),
                working_directory="/workspace/repo/",
                agents_dir=agents_dir,
                expected_names=("cr-correctness", "cr-security"),
            )

        assert {s["name"] for s in result} == {"cr-security"}
        assert any("absent=cr-correctness" in r.message and "loaded 1/2 expected" in r.message for r in caplog.records)

    def test_logs_error_when_agents_dir_is_missing(self, tmp_path, mock_model, mock_backend, caplog):
        # A missing dir is the whole capability gone (every dimension uncovered), so it logs louder
        # than one bad charter, not quieter.
        import logging

        from automation.agent.subagents import load_builtin_code_review_detectors

        with caplog.at_level(logging.ERROR, logger="daiv.agent"):
            result = load_builtin_code_review_detectors(
                mock_model,
                FakeWorkspace(mock_backend),
                working_directory="/workspace/repo/",
                agents_dir=tmp_path / "does-not-exist",
            )

        assert result == []
        assert any(r.levelno == logging.ERROR and "not found" in r.message for r in caplog.records)

    def test_no_error_logged_when_all_load(self, tmp_path, mock_model, mock_backend, caplog):
        import logging

        from automation.agent.subagents import load_builtin_code_review_detectors

        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        (agents_dir / "cr-security.md").write_text(_make_subagent_md(name="cr-security", description="Good", body="y"))

        with caplog.at_level(logging.ERROR, logger="daiv.agent"):
            load_builtin_code_review_detectors(
                mock_model,
                FakeWorkspace(mock_backend),
                working_directory="/workspace/repo/",
                agents_dir=agents_dir,
                expected_names=("cr-security",),
            )
        assert not [r for r in caplog.records if "unavailable" in r.message]

    def test_detectors_compiled_without_response_format(self, tmp_path, mock_model, mock_backend):
        # Detectors are prose reporters: a response_format would force tool_choice="any", remove
        # the natural text stop, and re-open the runaway-loop failure mode the structured pipeline
        # had. Assert no compiled detector carries one.
        from automation.agent.subagents import load_builtin_code_review_detectors

        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        (agents_dir / "cr-correctness.md").write_text(
            _make_subagent_md(name="cr-correctness", description="Correctness detector", body="Find correctness bugs.")
        )
        (agents_dir / "cr-security.md").write_text(
            _make_subagent_md(name="cr-security", description="Security detector", body="Find security bugs.")
        )

        with patch("automation.agent.subagents.create_agent") as mock_create:
            load_builtin_code_review_detectors(
                mock_model, FakeWorkspace(mock_backend), working_directory="/workspace/repo/", agents_dir=agents_dir
            )

        assert mock_create.call_count == 2
        assert all(call.kwargs.get("response_format") is None for call in mock_create.call_args_list)

    async def test_a_detector_falls_back_to_the_runs_model_first(self, tmp_path, mock_backend):
        from automation.agent.subagents import load_builtin_code_review_detectors

        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        (agents_dir / "cr-security.md").write_text(
            _make_subagent_md(name="cr-security", description="Security", body="y", model="some:override")
        )
        (agents_dir / "cr-tests.md").write_text(_make_subagent_md(name="cr-tests", description="Tests", body="y"))
        run_model, fallback = Mock(), Mock()

        with (
            patch("automation.agent.configured_models.get_model", return_value=Mock()),
            patch("automation.agent.subagents.create_agent") as create_agent,
        ):
            load_builtin_code_review_detectors(
                run_model, FakeWorkspace(mock_backend), "/workspace/repo/", [fallback], agents_dir=agents_dir
            )

        fallbacks = {
            c.kwargs["name"]: [m.models for m in c.kwargs["middleware"] if isinstance(m, ModelFallbackMiddleware)]
            for c in create_agent.call_args_list
        }
        assert fallbacks == {"cr-security": [[run_model, fallback]], "cr-tests": [[fallback]]}

    def test_detector_model_override_used_when_valid(self, tmp_path, mock_model, mock_backend):
        # A charter `model:` override must actually replace the default for that detector. The two
        # failure branches (config typo / env error) are tested; pin the happy path so a regression
        # that ignored the override (always compiling with the parent model) would be caught.
        from automation.agent.subagents import load_builtin_code_review_detectors

        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        (agents_dir / "cr-security.md").write_text(
            _make_subagent_md(name="cr-security", description="Good", body="y", model="some:override")
        )
        override_model = Mock()

        with (
            patch("automation.agent.configured_models.get_model", return_value=override_model) as get_model,
            patch("automation.agent.subagents.create_agent") as mock_create,
        ):
            load_builtin_code_review_detectors(
                mock_model, FakeWorkspace(mock_backend), working_directory="/workspace/repo/", agents_dir=agents_dir
            )

        get_model.assert_called_once_with(model="some:override", thinking_level=None)
        assert mock_create.call_args.kwargs["model"] is override_model


RUN_MODEL = Mock(name="run-model")


def _configured(configured: dict) -> ConfiguredModels:
    return ConfiguredModels(
        "subagent",
        {name: ModelChoice(model=spec) for name, spec in configured.items()},
        chain=ModelChain(names=("fake:run",), thinking_level="high"),
    )


def _served_by(create_agent: Mock) -> dict:
    return {c.kwargs["name"]: c.kwargs["model"] for c in create_agent.call_args_list}


class TestConfiguredDetectorModels:
    def _load(
        self,
        tmp_path,
        models: FakeModels,
        *,
        configured: dict,
        charters: dict | None = None,
        levels: dict | None = None,
        inherited: ModelChoice = EMPTY_CHOICE,
    ):
        from automation.agent.subagents import load_builtin_code_review_detectors

        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        charters = charters if charters is not None else {"cr-security": "fake:charter", "cr-tests": None}
        for name, model in charters.items():
            charter = _make_subagent_md(
                name=name, description=name, model=model, thinking_level=(levels or {}).get(name)
            )
            (agents_dir / f"{name}.md").write_text(charter)
        with (
            patch("automation.agent.configured_models.get_model", models),
            patch("automation.agent.subagents.create_agent") as create_agent,
        ):
            load_builtin_code_review_detectors(
                RUN_MODEL,
                FakeWorkspace(),
                "/workspace/repo/",
                agents_dir=agents_dir,
                expected_names=tuple(charters),
                configured_models=_configured(configured),
                inherited=inherited,
            )
        return _served_by(create_agent)

    def test_a_configured_entry_beats_the_charter_model_which_beats_the_runs(self, tmp_path):
        models = FakeModels("fake:charter", "fake:configured")

        served = self._load(tmp_path, models, configured={"cr-security": "fake:configured"})

        assert served == {"cr-security": models.by_spec["fake:configured"], "cr-tests": RUN_MODEL}

    def test_an_unusable_entry_falls_back_to_the_charter_model(self, tmp_path):
        models = FakeModels("fake:charter")

        served = self._load(
            tmp_path, models, configured={"cr-tests": "nosuch:model"}, charters={"cr-tests": "fake:charter"}
        )

        assert served == {"cr-tests": models.by_spec["fake:charter"]}

    def test_an_invalid_charter_model_without_an_entry_still_skips_the_detector(self, tmp_path):
        served = self._load(
            tmp_path, FakeModels(), configured={"cr-security": "nosuch:model"}, charters={"cr-tests": "broken:charter"}
        )

        assert served == {}

    def test_a_charter_thinking_level_builds_the_detector_at_it(self, tmp_path):
        models = FakeModels("fake:run")

        self._load(tmp_path, models, configured={}, charters={"cr-tests": None}, levels={"cr-tests": "high"})

        assert ("fake:run", "high") in models.calls

    def test_detectors_inherit_the_code_review_skill_choice(self, tmp_path):
        models = FakeModels("fake:skill")

        self._load(
            tmp_path, models, configured={}, charters={"cr-tests": None}, inherited=ModelChoice("fake:skill", "medium")
        )

        assert models.calls == [("fake:skill", "medium")]

    def test_a_bad_charter_thinking_level_is_dropped_with_a_warning_naming_the_file(self, tmp_path, caplog):
        models = FakeModels("fake:run")

        with caplog.at_level(logging.WARNING):
            served = self._load(
                tmp_path, models, configured={}, charters={"cr-tests": None}, levels={"cr-tests": "bogus"}
            )

        assert served == {"cr-tests": RUN_MODEL}
        assert any("cr-tests.md" in r.message and r.levelno == logging.WARNING for r in caplog.records)


class TestConfiguredCustomSubagentModels:
    async def _load(
        self, tmp_path, models: FakeModels, *, configured: dict, file_model: str | None, file_level: str | None = None
    ):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "mine.md").write_text(
            _make_subagent_md(name="mine", description="Mine", model=file_model, thinking_level=file_level)
        )
        ctx = Mock()
        ctx.gitrepo.working_dir = str(tmp_path / "repo")
        with (
            patch("automation.agent.configured_models.get_model", models),
            patch("automation.agent.subagents.create_agent") as create_agent,
        ):
            await load_custom_subagents(
                model=RUN_MODEL,
                workspace=_workspace(DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True), sandbox=True),
                runtime=ctx,
                sources=["/repo/.agents/subagents"],
                working_directory="/workspace/repo/",
                configured_models=_configured(configured),
            )
        return _served_by(create_agent)

    async def test_a_configured_entry_beats_the_files_model(self, tmp_path):
        models = FakeModels("fake:file", "fake:configured")

        served = await self._load(tmp_path, models, configured={"mine": "fake:configured"}, file_model="fake:file")

        assert served == {"mine": models.by_spec["fake:configured"]}

    async def test_a_custom_subagent_file_thinking_level_is_honoured(self, tmp_path):
        models = FakeModels("fake:run")

        await self._load(tmp_path, models, configured={}, file_model="fake:run", file_level="xhigh")

        assert ("fake:run", "xhigh") in models.calls

    async def test_an_invalid_file_model_without_an_entry_still_skips_the_subagent(self, tmp_path):
        served = await self._load(tmp_path, FakeModels(), configured={}, file_model="broken:file")

        assert served == {}


DOCS_TOOL = "mcp__plugin_fixture_docs__"


class TestPluginSubagents:
    """``load_plugin_subagents``: each is a general-purpose subagent, but for its prompt, its model and its tools."""

    MCP_TOOLS = (f"{DOCS_TOOL}read", f"{DOCS_TOOL}list", "mcp__plugin_other_docs__read", "rt_search")

    async def _load(
        self,
        *frontmatters: str,
        models: FakeModels | None = None,
        configured: dict | None = None,
        sandbox: bool = True,
        web: bool = True,
        mcp: Iterable[str] = MCP_TOOLS,
        deferred: bool = True,
    ) -> SimpleNamespace:
        files = {
            f"agents/helper{number or ''}.md": f"---\ndescription: Helps\n{frontmatter}\n---\nYou help.\n"
            for number, frontmatter in enumerate(frontmatters)
        }
        plugin = RunPlugin("fixture", "a" * 96, read(plugin_json(name="fixture") | files))
        assert plugin.manifest.skipped == ()

        async def download(paths):
            return [Mock(error=None, content=files[path.removeprefix(f"{plugin.root}/")].encode()) for path in paths]

        backend = Mock(spec=BackendProtocol, adownload_files=AsyncMock(side_effect=download))
        shared = {
            "model": RUN_MODEL,
            "workspace": _workspace(backend, sandbox=sandbox),
            "runtime": Mock(git_platform=GitPlatform.GITLAB),
            "working_directory": "/workspace/repo/",
            "web_search_enabled": web,
            "web_fetch_enabled": web,
            "mcp_tools": [mcp_tool(name) for name in mcp],
        }
        configured_models = _configured(configured or {})
        with (
            patch("automation.agent.configured_models.get_model", models or FakeModels()),
            patch("automation.agent.subagents.create_agent") as create_agent,
            patch.object(deferred_settings, "ENABLED", deferred),
        ):
            create_agent.return_value.ainvoke = AsyncMock(return_value={})
            create_general_purpose_subagent(**shared)
            loaded = await load_plugin_subagents(
                PluginSubagents([plugin]),
                **shared,
                configured_models=configured_models,
                models=AgentModels(default="fake:default", max="fake:max", entries=configured_models.entries),
            )
            compiled_on_load = create_agent.call_count - 1
            for subagent in [*loaded, *loaded]:
                await subagent["runnable"].ainvoke({"messages": []})
        general, *plugins = [built.kwargs for built in create_agent.call_args_list]
        return SimpleNamespace(
            built=plugins,
            tools=[self._tools(built) for built in plugins],
            general=self._tools(general),
            compiled_on_load=compiled_on_load,
        )

    @staticmethod
    def _tools(built: dict) -> set[str]:
        offered = [*built["tools"], *(tool for m in built["middleware"] for tool in getattr(m, "tools", None) or ())]
        return {tool.name for tool in offered}

    async def test_is_compiled_once_when_a_run_first_delegates_to_it(self):
        loaded = await self._load("name: a", "name: b")
        assert (loaded.compiled_on_load, len(loaded.built)) == (0, 2)

    async def test_keeps_its_own_step_limit_under_a_parent_run(self):
        limits = []

        class RecordLimit(AgentMiddleware):
            async def abefore_model(self, state, runtime):
                limits.append(get_config()["recursion_limit"])

        def build():
            model = GenericFakeChatModel(messages=iter([AIMessage("Done")]))
            return create_agent(model, middleware=[RecordLimit()])

        async def parent(state: dict) -> dict:
            await build().ainvoke(state)
            return await _compiled_on_first_use(build).ainvoke(state)

        run = RunnableLambda(lambda state: state, afunc=parent)
        await run.ainvoke({"messages": [HumanMessage("Go")]}, {"recursion_limit": 500})

        direct, lazy = limits
        assert lazy == direct > 500

    async def test_runs_its_own_prompt_under_its_full_name(self):
        [built] = (await self._load("name: other")).built
        assert built["name"] == "fixture:other"
        assert built["system_prompt"].startswith("You help.\n\n")

    @pytest.mark.parametrize("deferred", [True, False], ids=["deferred", "bound"])
    async def test_gets_the_general_purpose_tools_without_a_tools_field(self, deferred):
        loaded = await self._load("name: a", "disallowedTools: Bash", "disallowedTools: Bash(rm *)", deferred=deferred)
        assert {"bash", "gitlab", "rt_search", f"{DOCS_TOOL}read"} <= loaded.general
        assert loaded.tools == [loaded.general, loaded.general - {"bash"}, loaded.general - {"bash"}]

    @pytest.mark.parametrize("deferred", [True, False], ids=["deferred", "bound"])
    @pytest.mark.parametrize(
        ("frontmatter", "expected"),
        [
            (
                f"tools: Read, WebSearch, WebFetch, TodoWrite, Bash, {DOCS_TOOL}*",
                {"read_file", "ls", "web_search", "web_fetch", "write_todos", "bash"}
                | {f"{DOCS_TOOL}read", f"{DOCS_TOOL}list"},
            ),
            ("tools: LSP", set()),
        ],
    )
    async def test_gets_only_the_tools_it_names(self, frontmatter, expected, deferred):
        assert (await self._load(frontmatter, deferred=deferred)).tools == [expected]

    async def test_never_gets_a_tool_the_run_lacks(self):
        frontmatter = f"tools: [Read, Bash, WebSearch, {DOCS_TOOL}read]"
        loaded = await self._load(frontmatter, sandbox=False, web=False, mcp=())
        assert loaded.tools == [{"read_file", "ls"}]
        assert loaded.tools[0] <= loaded.general

    async def test_loses_the_prompt_of_the_tools_it_may_not_use(self):
        [built] = (await self._load("tools: Read")).built
        kinds = {type(middleware) for middleware in built["middleware"]}
        assert not kinds & {GitPlatformMiddleware, SandboxMiddleware, WebFetchMiddleware, WebSearchMiddleware}
        assert {DAIVFilesystemMiddleware, LoopBreakerMiddleware} <= kinds

    @pytest.mark.parametrize("max_content", ["50000", "200000"])
    async def test_reads_the_end_of_a_long_page_with_web_fetch_alone(self, httpx_mock, monkeypatch, max_content):
        monkeypatch.setenv("DAIV_WEB_FETCH_MAX_CONTENT_CHARS", max_content)
        cache.clear()
        text = "".join(f"{position:09d}." for position in range(0, 120_000, 10))
        httpx_mock.add_response(headers={"content-type": "text/html"}, text=f"<main>{text}</main>")
        calls = [
            {
                "name": "web_fetch",
                "args": {"url": "https://docs.test/", "prompt": "", "start_index": start},
                "id": call_id,
            }
            for call_id, start in (("first", 0), ("last", 119_900))
        ]
        replies = [*(AIMessage("", tool_calls=[call]) for call in calls), AIMessage("Done")]
        model = _Orchestrator(messages=iter(replies))
        agent_file = b"---\nname: a\ndescription: Reads\ntools: WebFetch\n---\nYou read.\n"
        files = plugin_json(name="fixture") | {"agents/a.md": agent_file.decode()}
        plugin = RunPlugin("fixture", "a" * 96, read(files))
        download = AsyncMock(return_value=[Mock(error=None, content=agent_file)])
        backend = Mock(spec=BackendProtocol, adownload_files=download)

        [subagent] = await load_plugin_subagents(
            PluginSubagents([plugin]),
            model,
            _workspace(backend, sandbox=False),
            Mock(git_platform=GitPlatform.GITLAB),
            "/workspace/repo/",
            configured_models=_configured({}),
            models=AgentModels(),
        )
        result = await subagent["runnable"].ainvoke({"messages": [HumanMessage("Read it")]})

        first, last = [message.content for message in result["messages"] if isinstance(message, ToolMessage)]
        assert first.startswith("Note: This is only a part of the page: the first ") and text[:50_000] in first
        assert last.endswith(f"\nContents of https://docs.test/:\n{text[-100:]}")
        backend.awrite.assert_not_called()

    async def test_runs_on_the_model_its_alias_stands_for_else_on_the_runs(self):
        models = FakeModels("fake:default")
        loaded = await self._load("model: sonnet", "model: inherit", models=models)
        assert [built["model"] for built in loaded.built] == [models.by_spec["fake:default"], RUN_MODEL]

    async def test_the_operators_entry_wins(self):
        models = FakeModels("fake:default", "fake:entry")
        loaded = await self._load("model: sonnet", models=models, configured={"fixture:helper": "fake:entry"})
        assert loaded.built[0]["model"] is models.by_spec["fake:entry"]

    async def test_runs_on_the_runs_model_when_its_own_cannot_be_built(self, caplog, monkeypatch):
        monkeypatch.setattr("automation.agent.configured_models._reported", set())
        with caplog.at_level(logging.INFO, logger="daiv.agent"):
            loaded = await self._load("model: sonnet", "model: sonnet")
        assert [built["model"] for built in loaded.built] == [RUN_MODEL] * 2
        reports = [record for record in caplog.records if "subagent model 'fake:default'" in record.getMessage()]
        assert [record.levelno for record in reports] == [logging.ERROR]


def _guarded(inner: Mock, step_limit: int = 200):
    return SubagentGuard(inner, "cr-correctness", step_limit).as_runnable()


class TestSubagentGuard:
    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            pytest.param(GraphRecursionError("secret detail"), "it reached its step limit", id="step-limit"),
            pytest.param(openai.OpenAIError("secret detail"), "a call to its model failed", id="provider"),
            pytest.param(
                StreamChunkTimeoutError(120, model_name="secret detail", chunks_received=0),
                "a call to its model failed",
                id="stall",
            ),
            pytest.param(RuntimeError("secret detail"), "an internal error stopped it", id="other"),
        ],
    )
    async def test_a_crash_becomes_an_error_report_that_only_names_its_kind(self, error, reason, caplog):
        inner = Mock(ainvoke=AsyncMock(side_effect=error))

        result = await _guarded(inner).ainvoke({"messages": []})

        assert result["messages"][-1].content == f"ERROR: subagent 'cr-correctness' produced no report: {reason}."
        assert [r.exc_info[1] for r in caplog.records if r.levelno == logging.ERROR] == [error]

    async def test_cancellation_is_not_swallowed(self):
        inner = Mock(ainvoke=AsyncMock(side_effect=asyncio.CancelledError()))

        with pytest.raises(asyncio.CancelledError):
            await _guarded(inner).ainvoke({"messages": []})

    @pytest.mark.parametrize("content", ["", " \n", [{"type": "thinking", "thinking": "hmm", "signature": "s"}]])
    async def test_a_final_reply_without_text_is_an_error_report(self, content):
        remark = AIMessage(content="Now let me verify", tool_calls=[{"name": "ls", "args": {}, "id": "c"}])
        inner = Mock(ainvoke=AsyncMock(return_value={"messages": [remark, AIMessage(content=content)]}))

        result = await _guarded(inner).ainvoke({"messages": []})

        assert result["messages"][-1].content.startswith("ERROR: ")
        assert "empty" in result["messages"][-1].content

    async def test_a_report_passes_through(self):
        report = {"messages": [AIMessage(content="No findings.")]}

        assert await _guarded(Mock(ainvoke=AsyncMock(return_value=report))).ainvoke({"messages": []}) == report

    @pytest.mark.parametrize(("run_limit", "expected"), [(500, 200), (80, 80)])
    async def test_the_subagent_gets_the_lower_of_its_limit_and_the_runs(self, run_limit, expected):
        inner = Mock(ainvoke=AsyncMock(return_value={"messages": [AIMessage(content="ok")]}))

        await _guarded(inner).ainvoke({"messages": []}, {"recursion_limit": run_limit})

        assert inner.ainvoke.call_args.args[1]["recursion_limit"] == expected


class _RestlessDetector(BaseChatModel):
    """Calls a tool, with new arguments each time, whenever it may. Its first report is cut off if ``cut_off``."""

    cut_off: bool = False

    @property
    def _llm_type(self) -> str:
        return "restless"

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        return self.bind(tool_choice=tool_choice)

    def _generate(self, messages, stop=None, run_manager=None, *, tool_choice=None, **kwargs) -> ChatResult:
        call = {"name": "ls", "args": {"path": f"/{len(messages)}"}, "id": f"call_{len(messages)}"}
        rounds = sum(isinstance(m, ToolMessage) for m in messages)
        reply = AIMessage(f"Report after {rounds}") if tool_choice == "none" else AIMessage("", tool_calls=[call])
        if self.cut_off and tool_choice == "none" and messages[-1].content != TRUNCATED_RESPONSE_NUDGE:
            reply = AIMessage("Repo", response_metadata={"normalized_finish_reason": "length"})
        return ChatResult(generations=[ChatGeneration(message=reply)])


class _Orchestrator(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


class TestDetectorStepLimit:
    @pytest.mark.parametrize("cut_off", [False, True])
    @pytest.mark.parametrize("step_limit", [40, 41, 42, 43])
    async def test_parallel_tasks_of_one_detector_each_end_on_a_report(self, tmp_path, step_limit, cut_off):
        from automation.agent.subagents import load_builtin_code_review_detectors

        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        (agents_dir / "cr-tests.md").write_text(_make_subagent_md(name="cr-tests", description="Tests", body="y"))
        backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        with patch("automation.agent.subagents.DETECTOR_STEP_LIMIT", step_limit):
            detectors = load_builtin_code_review_detectors(
                _RestlessDetector(cut_off=cut_off),
                FakeWorkspace(backend),
                "/",
                agents_dir=agents_dir,
                expected_names=("cr-tests",),
            )
        tasks = [
            {"name": "task", "args": {"description": "Review", "subagent_type": "cr-tests"}, "id": call_id}
            for call_id in ("a", "b")
        ]
        orchestrator = _Orchestrator(messages=iter([AIMessage("", tool_calls=tasks), AIMessage("Done")]))
        agent = create_deep_agent(model=orchestrator, subagents=detectors, checkpointer=InMemorySaver())

        result = await agent.ainvoke(
            {"messages": [HumanMessage("review")]}, {"configurable": {"thread_id": "t"}, "recursion_limit": 500}
        )

        reports = [m.content for m in result["messages"] if isinstance(m, ToolMessage)]
        assert len(reports) == 2
        for report in reports:
            assert report.startswith(f"{INCOMPLETE_REPORT_NOTICE}\n\nReport after ")
            assert int(report.rpartition(" ")[2]) >= step_limit // 2 - 3


async def _system_message_reaching_model(middleware: list, model) -> SystemMessage:
    """The system message the model receives once every model-call hook of ``middleware`` ran, as ``create_agent``
    nests them (first listed outermost)."""
    seen: list[ModelRequest] = []

    async def call_model(request: ModelRequest) -> ModelResponse:
        seen.append(request)
        return ModelResponse(result=[AIMessage(content="ok")])

    handler = call_model
    for hook in reversed([
        m
        for m in middleware
        if type(m).awrap_model_call is not AgentMiddleware.awrap_model_call
        or type(m).wrap_model_call is not AgentMiddleware.wrap_model_call
    ]):
        handler = partial(hook.awrap_model_call, handler=handler)
    await RunnableLambda(handler).ainvoke(
        ModelRequest(
            model=model,
            messages=[HumanMessage(content="hi")],
            system_message=SystemMessage(content="You are a subagent."),
            tools=[],
            state={"messages": [HumanMessage(content="hi")]},
            runtime=Mock(),
        )
    )
    return seen[-1].system_message


def _anthropic() -> ChatAnthropic:
    return ChatAnthropic(model="claude-haiku-4-5", api_key="x")


def _last_block_cache_control(system_message: SystemMessage) -> dict | None:
    content = system_message.content
    return content[-1].get("cache_control") if isinstance(content, list) and isinstance(content[-1], dict) else None


class TestSubagentSystemPromptCacheBreakpoint:
    """Every subagent stack must leave the prompt-cache breakpoint on the system message the model receives."""

    @pytest.fixture
    def runtime_ctx(self, tmp_path):
        ctx = Mock()
        ctx.gitrepo.working_dir = str(tmp_path)
        return ctx

    async def test_general_purpose_with_sandbox_and_web_tools(self, runtime_ctx):
        model = _anthropic()
        middleware = _build_general_purpose_middleware(
            model,
            _workspace(Mock(spec=BackendProtocol), sandbox=True),
            runtime_ctx,
            web_search_enabled=True,
            web_fetch_enabled=True,
        )

        assert _last_block_cache_control(await _system_message_reaching_model(middleware, model))

    async def test_custom_subagent(self, tmp_path, runtime_ctx):
        from automation.agent.workspace.backends import DAIVFilesystemBackend

        subagents_dir = tmp_path / "repo" / ".agents" / "subagents"
        subagents_dir.mkdir(parents=True)
        (subagents_dir / "my-agent.md").write_text(_make_subagent_md(name="my-agent", description="Does things"))
        model = _anthropic()

        with patch("automation.agent.subagents.create_agent") as create_agent:
            await load_custom_subagents(
                model=model,
                workspace=_workspace(DAIVFilesystemBackend(root_dir=tmp_path, virtual_mode=True), sandbox=True),
                runtime=runtime_ctx,
                sources=["/repo/.agents/subagents"],
                working_directory="/workspace/repo/",
            )

        middleware = create_agent.call_args.kwargs["middleware"]
        assert _last_block_cache_control(await _system_message_reaching_model(middleware, model))

    async def test_explore(self):
        model = _anthropic()

        with patch("automation.agent.subagents.create_agent") as create_agent:
            create_explore_subagent(
                _workspace(Mock(spec=BackendProtocol), sandbox=True), "/workspace/repo/", model=model
            )

        middleware = create_agent.call_args.kwargs["middleware"]
        assert _last_block_cache_control(await _system_message_reaching_model(middleware, model))

    async def test_detector(self):
        model = _anthropic()
        middleware = _build_detector_middleware(model, FakeWorkspace())

        assert _last_block_cache_control(await _system_message_reaching_model(middleware, model))
