from datetime import UTC, datetime
from unittest.mock import MagicMock, Mock, patch
from zoneinfo import ZoneInfo

from django.utils import timezone

import pytest
from deepagents.backends.protocol import BackendProtocol
from deepagents.middleware.memory import MemoryMiddleware
from langchain.agents.middleware import ModelFallbackMiddleware, ModelRequest
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.runnables import RunnableLambda

from automation.agent.chat_models import ChatOpenRouter
from automation.agent.constants import REPO_PATH
from automation.agent.diff_to_metadata.graph import create_diff_to_metadata_graph, dynamic_system_prompt
from automation.agent.diff_to_metadata.prompts import memory_section
from automation.agent.middlewares.memory import AgentsMemoryMiddleware
from automation.agent.workspace.backends import build_disk_workspace_backend
from tests.unit_tests.automation.agent.configured_model_fakes import FakeModels
from tests.unit_tests.conftest import OPENROUTER_CACHE_SETTINGS, model_attempts_with_failing_primary


async def test_context_files_are_read_through_the_workspace_backend(tmp_path):
    """A sandbox run edits the context file in the sandbox, not in the worker's clone, so the metadata reads the run's
    workspace."""
    clone = tmp_path / "clone"
    (clone / ".agents").mkdir(parents=True)
    (clone / "AGENTS.md").write_text("Use conventional commits.")
    (clone / ".agents" / "AGENTS.md").write_text("Scope is the app name.")
    ctx = Mock()
    ctx.config.context_file_name = "AGENTS.md"
    middlewares = []

    def fake_create_agent(**kwargs):
        middlewares.extend(kwargs["middleware"])
        return RunnableLambda(lambda _input: {})

    with (
        patch("automation.agent.diff_to_metadata.graph.get_model"),
        patch("automation.agent.diff_to_metadata.graph.create_agent", side_effect=fake_create_agent),
    ):
        create_diff_to_metadata_graph(
            ["model"], ctx=ctx, backend=build_disk_workspace_backend(clone), include_pr_metadata=False
        )
    memory = next(middleware for middleware in middlewares if isinstance(middleware, MemoryMiddleware))

    update = await memory.abefore_agent({}, Mock(), {})

    assert update["memory_contents"] == {
        "/workspace/repo/AGENTS.md": "Use conventional commits.",
        "/workspace/repo/.agents/AGENTS.md": "Scope is the app name.",
    }


def test_memory_files_load_without_the_main_agents_guidelines():
    """This agent has no tools and its own rules for using memory, so the files come in a bare section."""
    ctx = MagicMock()
    ctx.config.context_file_name = "AGENTS.md"

    with (
        patch("automation.agent.diff_to_metadata.graph.get_model") as get_model,
        patch(
            "automation.agent.diff_to_metadata.graph.AgentsMemoryMiddleware", wraps=AgentsMemoryMiddleware
        ) as build_memory,
    ):
        get_model.return_value = FakeListChatModel(responses=["ok"])
        create_diff_to_metadata_graph(model_names=["m"], ctx=ctx, backend=MagicMock())

    assert build_memory.call_args.args[1:] == (REPO_PATH, "AGENTS.md", memory_section)


def test_a_sibling_repositorys_memory_files_are_read_from_its_own_path():
    ctx = MagicMock()
    ctx.config.context_file_name = "AGENTS.md"

    with (
        patch("automation.agent.diff_to_metadata.graph.get_model") as get_model,
        patch(
            "automation.agent.diff_to_metadata.graph.AgentsMemoryMiddleware", wraps=AgentsMemoryMiddleware
        ) as build_memory,
    ):
        get_model.return_value = FakeListChatModel(responses=["ok"])
        create_diff_to_metadata_graph(
            model_names=["m"], ctx=ctx, backend=MagicMock(), repo_path="/workspace/repos/g/mod"
        )

    assert build_memory.call_args.args[1:] == ("/workspace/repos/g/mod", "AGENTS.md", memory_section)


def test_a_fallback_that_cannot_be_built_is_left_out():
    models = FakeModels("primary", "fb-2")

    with (
        patch("automation.agent.diff_to_metadata.graph.get_model", models),
        patch("automation.agent.configured_models.get_model", models),
        patch("automation.agent.diff_to_metadata.graph.create_agent") as create_agent,
    ):
        create_diff_to_metadata_graph(
            ["primary", "broken", "fb-2"], ctx=Mock(), backend=Mock(spec=BackendProtocol), include_commit_message=False
        )

    middleware = create_agent.call_args.kwargs["middleware"]
    [fallback] = [m for m in middleware if isinstance(m, ModelFallbackMiddleware)]
    assert fallback.models == [models.by_spec["fb-2"]]


async def test_fallback_attempt_carries_no_openrouter_cache_control():
    primary = ChatOpenRouter(model="anthropic/claude-haiku-4.5", api_key="x")
    fallback = ChatOpenRouter(model="openai/gpt-5.4", api_key="x")

    with (
        patch("automation.agent.diff_to_metadata.graph.get_model", return_value=primary),
        patch("automation.agent.configured_models.get_model", return_value=fallback),
        patch("automation.agent.diff_to_metadata.graph.create_agent") as create_agent,
    ):
        create_diff_to_metadata_graph(
            ["primary", "fallback"], ctx=Mock(), backend=Mock(spec=BackendProtocol), include_commit_message=False
        )

    assert await model_attempts_with_failing_primary(create_agent.call_args.kwargs["middleware"], primary) == [
        (primary, OPENROUTER_CACHE_SETTINGS),
        (fallback, {}),
    ]


@pytest.mark.parametrize("model_name", ["claude-sonnet-5-6", "claude-opus-5-6"])
async def test_a_claude_5_6_model_is_not_forced_to_call_a_tool(tmp_path, model_name):
    ctx = Mock()
    ctx.config.context_file_name = "AGENTS.md"

    class RequestSentError(Exception):
        pass

    with (
        patch(
            "automation.agent.diff_to_metadata.graph.get_model",
            return_value=ChatAnthropic(model=model_name, api_key="k"),
        ),
        patch.object(ChatAnthropic, "_acreate", side_effect=RequestSentError) as send,
    ):
        graph = create_diff_to_metadata_graph(
            ["primary"], ctx=ctx, backend=build_disk_workspace_backend(tmp_path), include_pr_metadata=False
        )
        with pytest.raises(RequestSentError):
            await graph.ainvoke({"diff": "+x"})

    payload = send.call_args.args[0]
    assert payload["output_config"]["format"]["type"] == "json_schema"
    assert "tool_choice" not in payload


def test_the_prompt_gives_the_date_of_the_active_time_zone(monkeypatch):
    monkeypatch.setattr("django.utils.timezone.now", lambda: datetime(2026, 12, 31, 23, 30, tzinfo=UTC))
    request = ModelRequest(
        model=MagicMock(), messages=[], system_prompt=None, tools=[], state=MagicMock(), runtime=MagicMock()
    )
    seen = []

    with timezone.override(ZoneInfo("Europe/Berlin")):
        dynamic_system_prompt.wrap_model_call(request, lambda req: seen.append(req.system_prompt))

    assert "Current date: 01 January, 2027." in seen[0]
