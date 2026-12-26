from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from pydantic.errors import PydanticInvalidForJsonSchema

from automation.agent.chat_models import ChatOpenRouter
from automation.agent.deferred.definitions import LOADED_TOOLS_ARTIFACT_KEY, LoadResult
from automation.agent.deferred.index import DeferredToolsIndex
from automation.agent.middlewares.deferred_tools import DeferredToolsMiddleware, inline_tool_definitions_middleware


def _make_tool(name: str, description: str) -> StructuredTool:
    return StructuredTool.from_function(func=lambda **kwargs: "ok", name=name, description=description)


def _request(
    *, system_prompt: str = "", tools: list | None = None, state: dict | None = None, model: object | None = None
) -> MagicMock:
    request = MagicMock()
    request.system_prompt = system_prompt
    request.tools = list(tools or [])
    request.state = state or {}
    request.model = model  # None → _model_name() == "" → non-frozen (today's behaviour)

    def _override(**kwargs) -> MagicMock:
        new = MagicMock()
        new.system_prompt = kwargs.get("system_prompt", request.system_prompt)
        new.tools = kwargs.get("tools", request.tools)
        new.state = request.state
        new.model = request.model
        new.override = _override
        return new

    request.override = _override
    return request


class TestDeferredToolsMiddleware:
    def test_exposes_tool_search_and_call_tool_via_tools_attr(self):
        middleware = DeferredToolsMiddleware(always_loaded=set())
        assert [t.name for t in middleware.tools] == ["tool_search", "call_tool"]

    def test_extra_tools_registered_via_tools_attr(self):
        # langchain.agents.factory collects middleware.tools into the runtime ToolNode.
        # If extra_tools (e.g. MCP tools) aren't exposed here, the model can "load" them via
        # tool_search but the ToolNode rejects the subsequent call as "not a valid tool".
        github = _make_tool("github_create_issue", "Create issue")
        sentry = _make_tool("sentry_find_orgs", "List orgs")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[github, sentry])
        names = [t.name for t in middleware.tools]
        assert names == ["tool_search", "call_tool", "github_create_issue", "sentry_find_orgs"]

    def test_state_schema_is_deferred_state(self):
        from automation.agent.deferred.state import DeferredToolsState

        middleware = DeferredToolsMiddleware(always_loaded=set())
        assert middleware.state_schema is DeferredToolsState

    async def test_appends_loaded_tools_to_request(self):
        github = _make_tool("github_create_issue", "Create issue")
        sentry = _make_tool("sentry_find_orgs", "List orgs")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[github, sentry])

        request = _request(state={"loaded_tool_names": {"github_create_issue"}})
        captured: dict = {}

        async def handler(req):
            captured["tools"] = list(req.tools)
            captured["system_prompt"] = req.system_prompt
            return MagicMock()

        await middleware.awrap_model_call(request, handler)

        tool_names = [t.name for t in captured["tools"]]
        assert "github_create_issue" in tool_names
        assert "sentry_find_orgs" not in tool_names

    async def test_always_loaded_tools_pass_through(self):
        read_file = _make_tool("read_file", "Read a file")
        github = _make_tool("github_create_issue", "Create issue")
        middleware = DeferredToolsMiddleware(always_loaded={"read_file"}, extra_tools=[github])

        request = _request(tools=[read_file], state={})
        captured: dict = {}

        async def handler(req):
            captured["tools"] = list(req.tools)
            return MagicMock()

        await middleware.awrap_model_call(request, handler)

        names = [t.name for t in captured["tools"]]
        assert "read_file" in names
        assert "github_create_issue" not in names

    async def test_deferred_request_tools_filtered_out(self):
        read_file = _make_tool("read_file", "Read a file")
        web_fetch = _make_tool("web_fetch", "Fetch a URL")
        middleware = DeferredToolsMiddleware(always_loaded={"read_file"})

        request = _request(tools=[read_file, web_fetch], state={})
        captured: dict = {}

        async def handler(req):
            captured["tools"] = list(req.tools)
            return MagicMock()

        await middleware.awrap_model_call(request, handler)

        names = [t.name for t in captured["tools"]]
        assert "read_file" in names
        assert "web_fetch" not in names

    async def test_request_tools_indexed_for_search(self):
        read_file = _make_tool("read_file", "Read a file")
        web_fetch = _make_tool("web_fetch", "Fetch a URL from the web")
        middleware = DeferredToolsMiddleware(always_loaded={"read_file"})

        request = _request(tools=[read_file, web_fetch], state={"loaded_tool_names": {"web_fetch"}})
        captured: dict = {}

        async def handler(req):
            captured["tools"] = list(req.tools)
            return MagicMock()

        await middleware.awrap_model_call(request, handler)

        names = [t.name for t in captured["tools"]]
        assert "web_fetch" in names

    async def test_appends_block_to_system_prompt(self):
        github = _make_tool("github_create_issue", "Create issue")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[github])

        request = _request(system_prompt="EXISTING PROMPT", state={})
        captured: dict = {}

        async def handler(req):
            captured["system_prompt"] = req.system_prompt
            return MagicMock()

        await middleware.awrap_model_call(request, handler)

        assert captured["system_prompt"].startswith("EXISTING PROMPT")
        assert "<available-deferred-tools>" in captured["system_prompt"]
        assert "github_create_issue" in captured["system_prompt"]

    async def test_system_prompt_is_byte_identical_regardless_of_loaded_state(self):
        # Cache-stability invariant: any per-call mutation of the system prompt invalidates
        # Anthropic's prompt cache from byte 0. The deferred-tools block must therefore be
        # the same in calls before and after a deferred tool is loaded.
        github = _make_tool("github_create_issue", "Create issue")
        sentry = _make_tool("sentry_find_orgs", "List orgs")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[github, sentry])

        captured: list[str] = []

        async def handler(req):
            captured.append(req.system_prompt)
            return MagicMock()

        # Before any deferred tool is loaded.
        await middleware.awrap_model_call(_request(system_prompt="P", state={}), handler)
        # After one is loaded.
        await middleware.awrap_model_call(
            _request(system_prompt="P", state={"loaded_tool_names": {"github_create_issue"}}), handler
        )
        # After both are loaded.
        await middleware.awrap_model_call(
            _request(system_prompt="P", state={"loaded_tool_names": {"github_create_issue", "sentry_find_orgs"}}),
            handler,
        )

        assert captured[0] == captured[1] == captured[2]
        assert "github_create_issue" in captured[0]
        assert "sentry_find_orgs" in captured[0]

    async def test_system_prompt_none_does_not_pollute(self):
        github = _make_tool("github_create_issue", "Create issue")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[github])

        request = _request(system_prompt=None, state={})
        captured: dict = {}

        async def handler(req):
            captured["system_prompt"] = req.system_prompt
            return MagicMock()

        await middleware.awrap_model_call(request, handler)

        assert not captured["system_prompt"].startswith("\n")
        assert "<available-deferred-tools>" in captured["system_prompt"]

    async def test_loaded_tools_appended_in_stable_index_order(self):
        # Cache-stability invariant: the tools array must grow monotonically by appending
        # in a deterministic order. Anthropic's prefix-match cache loses the previously
        # cached prefix if any earlier tool is reordered or replaced.
        a = _make_tool("a_tool", "A")
        b = _make_tool("b_tool", "B")
        c = _make_tool("c_tool", "C")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[a, b, c])

        captured: list[list[str]] = []

        async def handler(req):
            captured.append([t.name for t in req.tools])
            return MagicMock()

        # Load b first, then a — order of `loaded_tool_names` set is irrelevant; output
        # must follow index order (a, b, c) regardless.
        await middleware.awrap_model_call(_request(state={"loaded_tool_names": {"b_tool"}}), handler)
        await middleware.awrap_model_call(_request(state={"loaded_tool_names": {"a_tool", "b_tool"}}), handler)
        await middleware.awrap_model_call(
            _request(state={"loaded_tool_names": {"a_tool", "b_tool", "c_tool"}}), handler
        )

        # tool_search is the only always-loaded tool here; deferred order is index order.
        deferred_only = [[n for n in step if n != "tool_search"] for step in captured]
        assert deferred_only == [["b_tool"], ["a_tool", "b_tool"], ["a_tool", "b_tool", "c_tool"]]

    async def test_init_rejects_invalid_top_k(self):
        import pytest

        with pytest.raises(ValueError):
            DeferredToolsMiddleware(always_loaded=set(), top_k_default=10, top_k_max=5)
        with pytest.raises(ValueError):
            DeferredToolsMiddleware(always_loaded=set(), top_k_default=0, top_k_max=5)

    async def test_returns_handler_response(self):
        middleware = DeferredToolsMiddleware(always_loaded=set())
        sentinel = object()
        handler = AsyncMock(return_value=sentinel)

        result = await middleware.awrap_model_call(_request(), handler)
        assert result is sentinel

    def test_tool_search_is_always_loaded(self):
        # Even if the caller forgets, tool_search must be always-loaded — otherwise the
        # agent has no way to load deferred tools.
        middleware = DeferredToolsMiddleware(always_loaded=set())
        assert "tool_search" in middleware._always_loaded  # noqa: SLF001


class TestDeferredToolsMiddlewareCorrectiveMessages:
    # These drive the handler with a real ``ModelResponse`` (whose message list lives on ``.result``),
    # NOT a MagicMock — a MagicMock fabricates whatever attribute the code reads, so it would mask a
    # wrong attribute name (the corrective-nudge path reads/writes ``response.result``).
    @staticmethod
    def _response(*messages):
        from langchain.agents.middleware.types import ModelResponse

        return ModelResponse(result=list(messages))

    async def test_corrective_message_for_unloaded_tool_call(self):
        from langchain_core.messages import AIMessage, ToolMessage

        github = _make_tool("github_create_issue", "Create issue")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[github])

        ai_message = AIMessage(
            content="", tool_calls=[{"name": "github_create_issue", "id": "call_abc", "args": {}, "type": "tool_call"}]
        )

        async def handler(req):
            return self._response(ai_message)

        request = _request(state={})
        result = await middleware.awrap_model_call(request, handler)

        tool_messages = [m for m in result.result if isinstance(m, ToolMessage)]
        assert len(tool_messages) == 1
        assert tool_messages[0].tool_call_id == "call_abc"
        assert "tool_search" in tool_messages[0].content
        assert "github_create_issue" in tool_messages[0].content

    async def test_no_corrective_message_for_loaded_tool_call(self):
        from langchain_core.messages import AIMessage, ToolMessage

        github = _make_tool("github_create_issue", "Create issue")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[github])

        ai_message = AIMessage(
            content="", tool_calls=[{"name": "github_create_issue", "id": "call_abc", "args": {}, "type": "tool_call"}]
        )

        async def handler(req):
            return self._response(ai_message)

        request = _request(state={"loaded_tool_names": {"github_create_issue"}})
        result = await middleware.awrap_model_call(request, handler)

        assert not [m for m in result.result if isinstance(m, ToolMessage)]

    async def test_no_corrective_message_for_non_deferred_tool(self):
        from langchain_core.messages import AIMessage, ToolMessage

        middleware = DeferredToolsMiddleware(always_loaded={"read_file"})

        ai_message = AIMessage(
            content="",
            tool_calls=[{"name": "read_file", "id": "call_xyz", "args": {"path": "/x"}, "type": "tool_call"}],
        )

        async def handler(req):
            return self._response(ai_message)

        request = _request(state={})
        result = await middleware.awrap_model_call(request, handler)

        assert not [m for m in result.result if isinstance(m, ToolMessage)]

    async def test_corrective_message_for_each_unloaded_tool_call(self):
        from langchain_core.messages import AIMessage, ToolMessage

        a = _make_tool("github_create_issue", "Create issue")
        b = _make_tool("sentry_find_orgs", "List orgs")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[a, b])

        ai_message = AIMessage(
            content="",
            tool_calls=[
                {"name": "github_create_issue", "id": "call_1", "args": {}, "type": "tool_call"},
                {"name": "sentry_find_orgs", "id": "call_2", "args": {}, "type": "tool_call"},
            ],
        )

        async def handler(req):
            return self._response(ai_message)

        result = await middleware.awrap_model_call(_request(state={}), handler)

        tool_messages = [m for m in result.result if isinstance(m, ToolMessage)]
        assert sorted(m.tool_call_id for m in tool_messages) == ["call_1", "call_2"]

    async def test_response_without_result_attr_does_not_crash(self):
        # A handler that returns something other than a ModelResponse (no ``.result``) must degrade
        # to "no nudge", not raise — the getattr-with-default guard in _inject_corrective_messages.
        middleware = DeferredToolsMiddleware(always_loaded=set())

        class _Bare:
            pass

        async def handler(req):
            return _Bare()

        await middleware.awrap_model_call(_request(state={}), handler)

    async def test_stale_loaded_tool_name_dropped_with_warning(self, caplog):
        import logging

        github = _make_tool("github_create_issue", "Create issue")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[github])

        captured: dict = {}

        async def handler(req):
            captured["tools"] = list(req.tools)
            return MagicMock()

        with caplog.at_level(logging.WARNING, logger="daiv.tools"):
            await middleware.awrap_model_call(_request(state={"loaded_tool_names": {"removed_tool"}}), handler)

        assert "removed_tool" in caplog.text
        assert "github_create_issue" not in [t.name for t in captured["tools"]]


class TestDeferredToolsMiddlewareFrozenBinding:
    @staticmethod
    def _frozen_model():
        # ChatAnthropic exposes the name on ``.model`` — native Anthropic name matches the
        # "claude-" prefix in the default allowlist.
        return SimpleNamespace(model="claude-sonnet-5")

    @staticmethod
    def _non_frozen_model():
        # ChatOpenAI/ChatOpenRouter expose the name on ``.model_name``; GLM is not allowlisted.
        return SimpleNamespace(model_name="z-ai/glm-5.2")

    async def test_stale_loaded_name_still_warns_on_frozen_path(self, monkeypatch, caplog):
        # The stale-name diagnostic sits before the frozen/non-frozen split, so it must fire even for
        # a frozen model (whose loaded_tools list is never built). Pins it to that position: moving it
        # into the else branch would silence the warning for exactly the allowlisted (Claude) models.
        import logging

        from automation.agent.middlewares import deferred_tools as mw_module

        monkeypatch.setattr(mw_module.deferred_settings, "FROZEN_TOOLS_MODELS", ["claude-"])
        github = _make_tool("github_create_issue", "Create issue")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[github])

        captured: dict = {}

        async def handler(req):
            captured["tools"] = [t.name for t in req.tools]
            return MagicMock()

        with caplog.at_level(logging.WARNING, logger="daiv.tools"):
            await middleware.awrap_model_call(
                _request(state={"loaded_tool_names": {"removed_tool"}}, model=self._frozen_model()), handler
            )

        assert "removed_tool" in caplog.text
        assert captured["tools"] == ["tool_search"]  # frozen array: stale name warned, never bound

    async def test_frozen_array_identical_regardless_of_loaded_state(self, monkeypatch):
        # THE core invariant: for an allowlisted model the bound tools array is a pure function of
        # always_loaded + extra_tools — byte-identical whether loaded_tool_names is empty or full.
        from automation.agent.middlewares import deferred_tools as mw_module

        monkeypatch.setattr(mw_module.deferred_settings, "FROZEN_TOOLS_MODELS", ["claude-"])
        a = _make_tool("a_tool", "A")
        b = _make_tool("b_tool", "B")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[a, b])

        captured: list[list[str]] = []

        async def handler(req):
            captured.append([t.name for t in req.tools])
            return MagicMock()

        model = self._frozen_model()
        await middleware.awrap_model_call(_request(state={}, model=model), handler)
        await middleware.awrap_model_call(
            _request(state={"loaded_tool_names": {"a_tool", "b_tool"}}, model=model), handler
        )

        assert captured[0] == captured[1]
        assert captured[0] == ["tool_search"]  # loaded tools are delivered via content, never bound

    async def test_non_allowlisted_model_retains_array_append(self, monkeypatch):
        from automation.agent.middlewares import deferred_tools as mw_module

        monkeypatch.setattr(mw_module.deferred_settings, "FROZEN_TOOLS_MODELS", ["claude-"])
        a = _make_tool("a_tool", "A")
        b = _make_tool("b_tool", "B")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[a, b])

        captured: list[list[str]] = []

        async def handler(req):
            captured.append([t.name for t in req.tools])
            return MagicMock()

        model = self._non_frozen_model()
        await middleware.awrap_model_call(_request(state={"loaded_tool_names": {"b_tool"}}, model=model), handler)
        await middleware.awrap_model_call(
            _request(state={"loaded_tool_names": {"a_tool", "b_tool"}}, model=model), handler
        )

        deferred_only = [[n for n in step if n != "tool_search"] for step in captured]
        assert deferred_only == [["b_tool"], ["a_tool", "b_tool"]]  # index order, appended as today

    async def test_frozen_post_eviction_array_stays_frozen(self, monkeypatch):
        # Migration / post-summarization shape: loaded_tool_names is populated but no schema is in
        # the (mocked-away) message history. The frozen array must NOT re-bind the tool — recovery
        # is the model re-calling tool_search (idempotent re-delivery, Task 1), not array membership.
        from automation.agent.middlewares import deferred_tools as mw_module

        monkeypatch.setattr(mw_module.deferred_settings, "FROZEN_TOOLS_MODELS", ["claude-"])
        github = _make_tool("github_create_issue", "Create issue")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[github])

        captured: dict = {}

        async def handler(req):
            captured["tools"] = [t.name for t in req.tools]
            return MagicMock()

        await middleware.awrap_model_call(
            _request(state={"loaded_tool_names": {"github_create_issue"}}, model=self._frozen_model()), handler
        )

        assert "github_create_issue" not in captured["tools"]
        assert captured["tools"] == ["tool_search"]

    async def test_frozen_model_still_gets_corrective_for_unloaded_tool(self, monkeypatch):
        from langchain.agents.middleware.types import ModelResponse
        from langchain_core.messages import AIMessage, ToolMessage

        from automation.agent.middlewares import deferred_tools as mw_module

        monkeypatch.setattr(mw_module.deferred_settings, "FROZEN_TOOLS_MODELS", ["claude-"])
        github = _make_tool("github_create_issue", "Create issue")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[github])

        ai_message = AIMessage(
            content="", tool_calls=[{"name": "github_create_issue", "id": "call_z", "args": {}, "type": "tool_call"}]
        )

        async def handler(req):
            return ModelResponse(result=[ai_message])

        result = await middleware.awrap_model_call(_request(state={}, model=self._frozen_model()), handler)

        tool_messages = [m for m in result.result if isinstance(m, ToolMessage)]
        assert len(tool_messages) == 1
        assert "tool_search" in tool_messages[0].content

    async def test_empty_allowlist_disables_freezing(self, monkeypatch):
        # The documented kill-switch / rollback lever: an empty FROZEN_TOOLS_MODELS turns freezing
        # off even for a claude- model, so the array reverts to the append shape.
        from automation.agent.middlewares import deferred_tools as mw_module

        monkeypatch.setattr(mw_module.deferred_settings, "FROZEN_TOOLS_MODELS", [])
        a = _make_tool("a_tool", "A")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[a])

        captured: dict = {}

        async def handler(req):
            captured["tools"] = [t.name for t in req.tools]
            return MagicMock()

        await middleware.awrap_model_call(
            _request(state={"loaded_tool_names": {"a_tool"}}, model=self._frozen_model()), handler
        )

        assert "a_tool" in captured["tools"]  # appended despite the claude- model, because the allowlist is empty

    async def test_embed_off_gracefully_degrades_frozen_model_to_append(self, monkeypatch):
        # The footgun guard: EMBED_SCHEMAS_IN_RESULTS=False can't deliver schemas to a frozen model,
        # so freezing is forced off and even an allowlisted claude- model gets the tool bound in the
        # array (pre-change behaviour) instead of an empty, uncallable array.
        from automation.agent.middlewares import deferred_tools as mw_module

        monkeypatch.setattr(mw_module.deferred_settings, "FROZEN_TOOLS_MODELS", ["claude-"])
        monkeypatch.setattr(mw_module.deferred_settings, "EMBED_SCHEMAS_IN_RESULTS", False)
        a = _make_tool("a_tool", "A")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[a])

        captured: dict = {}

        async def handler(req):
            captured["tools"] = [t.name for t in req.tools]
            return MagicMock()

        await middleware.awrap_model_call(
            _request(state={"loaded_tool_names": {"a_tool"}}, model=self._frozen_model()), handler
        )

        assert "a_tool" in captured["tools"]  # bound despite the claude- model, because embedding is off


class TestModelNameGating:
    def test_model_name_prefers_model_name_then_model(self):
        from automation.agent.middlewares import deferred_tools as mw_module

        assert mw_module._model_name(SimpleNamespace(model_name="gpt-x")) == "gpt-x"
        assert mw_module._model_name(SimpleNamespace(model="claude-x")) == "claude-x"
        assert mw_module._model_name(None) == ""

    def test_empty_allowlist_is_never_frozen(self, monkeypatch):
        from automation.agent.middlewares import deferred_tools as mw_module

        monkeypatch.setattr(mw_module.deferred_settings, "FROZEN_TOOLS_MODELS", [])
        assert (
            mw_module._listed(SimpleNamespace(model="claude-sonnet-5"), mw_module.deferred_settings.FROZEN_TOOLS_MODELS)
            is False
        )

    def test_embed_off_forces_non_frozen_even_for_allowlisted_model(self, monkeypatch):
        # A frozen model receives schemas only via tool_search results, so freezing must be off
        # when embedding is off — otherwise it would get neither bound tools nor embedded schemas.
        from automation.agent.middlewares import deferred_tools as mw_module

        monkeypatch.setattr(mw_module.deferred_settings, "FROZEN_TOOLS_MODELS", ["claude-"])
        monkeypatch.setattr(mw_module.deferred_settings, "EMBED_SCHEMAS_IN_RESULTS", False)
        assert (
            mw_module._listed(SimpleNamespace(model="claude-sonnet-5"), mw_module.deferred_settings.FROZEN_TOOLS_MODELS)
            is False
        )

    def test_non_str_model_name_degrades_to_non_frozen_and_warns(self, monkeypatch, caplog):
        # The isinstance guard: a model whose name attribute isn't a str (unexpected shape) must
        # degrade to non-frozen instead of crashing on .startswith — and warn so it's visible.
        import logging

        from automation.agent.middlewares import deferred_tools as mw_module

        monkeypatch.setattr(mw_module.deferred_settings, "FROZEN_TOOLS_MODELS", ["claude-"])
        with caplog.at_level(logging.WARNING, logger="daiv.tools"):
            assert mw_module._listed(MagicMock(), mw_module.deferred_settings.FROZEN_TOOLS_MODELS) is False
        assert "no str name attribute" in caplog.text


class TestDeferredToolsMiddlewareArgCoercion:
    @staticmethod
    def _mcp_tool(name: str) -> StructuredTool:
        return StructuredTool(
            name=name,
            description="List incidents.",
            args_schema={
                "type": "object",
                "properties": {"monitorId": {"type": "integer"}, "timeRange": {"type": "string"}},
                "required": ["monitorId"],
            },
        )

    @staticmethod
    async def _middleware_with_index(*tools: StructuredTool, always_loaded: set[str] = frozenset()):
        middleware = DeferredToolsMiddleware(always_loaded=always_loaded, extra_tools=list(tools))
        await middleware.awrap_model_call(_request(), AsyncMock(return_value=MagicMock()))
        return middleware

    @staticmethod
    async def _run_tool_call(middleware: DeferredToolsMiddleware, tool: StructuredTool, args: dict) -> dict:
        from langgraph.prebuilt.tool_node import ToolCallRequest

        handler = AsyncMock()
        request = ToolCallRequest(
            tool_call={"name": tool.name, "args": args, "id": "call_1", "type": "tool_call"},
            tool=tool,
            state={},
            runtime=None,
        )
        await middleware.awrap_tool_call(request, handler)
        return handler.await_args.args[0].tool_call["args"]

    async def test_deferred_tool_call_gets_stringified_args_decoded(self):
        tool = self._mcp_tool("uptimerobot_list-incidents")
        middleware = await self._middleware_with_index(tool)
        original = {"monitorId": "784007076", "timeRange": "30"}

        args = await self._run_tool_call(middleware, tool, original)

        assert args == {"monitorId": 784007076, "timeRange": "30"}
        assert original == {"monitorId": "784007076", "timeRange": "30"}

    async def test_pydantic_tool_call_gets_stringified_list_decoded(self):
        from pydantic import BaseModel, Field

        class _Args(BaseModel):
            urls: list[str] = Field(description="URLs to fetch.")
            max_length: int | None = Field(default=None, description="Max characters.")

        tool = StructuredTool.from_function(
            func=lambda **kwargs: "ok", name="web_fetch", description="Fetch URLs.", args_schema=_Args
        )
        middleware = await self._middleware_with_index(tool)

        args = await self._run_tool_call(middleware, tool, {"urls": '["a", "b"]', "max_length": "500"})

        assert args == {"urls": ["a", "b"], "max_length": 500}

    async def test_always_loaded_tool_call_args_untouched(self):
        tool = self._mcp_tool("read_file")
        middleware = await self._middleware_with_index(tool, always_loaded={"read_file"})

        args = await self._run_tool_call(middleware, tool, {"monitorId": "7"})

        assert args == {"monitorId": "7"}

    async def test_tool_call_before_index_is_built_passes_through(self):
        tool = self._mcp_tool("uptimerobot_list-incidents")
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[tool])

        args = await self._run_tool_call(middleware, tool, {"monitorId": "7"})

        assert args == {"monitorId": "7"}

    @pytest.mark.parametrize("error", [PydanticInvalidForJsonSchema("no schema"), RuntimeError("boom")])
    async def test_schema_conversion_failure_passes_through(self, monkeypatch, error):
        from automation.agent.deferred import index as index_module

        tool = self._mcp_tool("uptimerobot_list-incidents")
        middleware = await self._middleware_with_index(tool)
        monkeypatch.setattr(index_module, "convert_to_openai_tool", MagicMock(side_effect=error))

        args = await self._run_tool_call(middleware, tool, {"monitorId": "7"})

        assert args == {"monitorId": "7"}

    async def test_decoding_failure_passes_original_args_through(self, monkeypatch, caplog):
        import logging

        from automation.agent.middlewares import deferred_tools as mw_module

        tool = self._mcp_tool("uptimerobot_list-incidents")
        middleware = await self._middleware_with_index(tool)
        monkeypatch.setattr(mw_module, "decode_stringified_args", MagicMock(side_effect=RuntimeError("boom")))

        with caplog.at_level(logging.ERROR, logger="daiv.tools"):
            args = await self._run_tool_call(middleware, tool, {"monitorId": "7"})

        assert args == {"monitorId": "7"}
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any("uptimerobot_list-incidents" in message for message in errors)


class TestInlineToolDefinitions:
    @staticmethod
    def _history() -> list:
        return [
            HumanMessage("open an issue"),
            AIMessage(
                content="",
                tool_calls=[{"name": "tool_search", "id": "ts", "args": {"select": ["gh_issue"]}, "type": "tool_call"}],
            ),
            ToolMessage("Loaded 1 tool(s).", tool_call_id="ts", artifact={LOADED_TOOLS_ARTIFACT_KEY: ["gh_issue"]}),
        ]

    async def _send(self, model, *, loaded: set[str] | None = None) -> ModelRequest:
        deferred = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[_make_tool("gh_issue", "Open an issue")])
        [inline] = inline_tool_definitions_middleware([deferred])
        request = ModelRequest(
            model=model,
            messages=self._history(),
            system_prompt="You are DAIV.",
            tools=[],
            state={"loaded_tool_names": loaded} if loaded else {},
            runtime=MagicMock(),
        )
        captured: dict = {}

        async def model_call(request):
            captured["request"] = request
            return ModelResponse(result=[AIMessage("ok")])

        async def inner(request):
            return await inline.awrap_model_call(request, model_call)

        await deferred.awrap_model_call(request, inner)
        return captured["request"]

    async def test_inline_model_gets_a_frozen_array_and_an_in_place_declaration(self):
        sent = await self._send(ChatAnthropic(model="claude-opus-5-5", api_key="sk-ant-x"), loaded={"gh_issue"})

        assert [t.name for t in sent.tools] == ["tool_search"]
        assert sent.messages[:3] == self._history()
        [declared] = sent.messages[3].content
        assert declared["type"] == "tool_addition"
        assert declared["tool"]["definition"]["name"] == "gh_issue"

    async def test_inline_model_off_the_frozen_list_still_keeps_the_array_frozen(self, monkeypatch):
        import automation.agent.middlewares.deferred_tools as mw_module

        monkeypatch.setattr(mw_module.deferred_settings, "FROZEN_TOOLS_MODELS", ["claude-"])
        model = ChatOpenAI(model="gpt-6-sol", api_key="sk-x", use_responses_api=True)

        sent = await self._send(model, loaded={"gh_issue"})

        assert [t.name for t in sent.tools] == ["tool_search"]
        assert sent.messages[3].content[0]["type"] == "additional_tools"

    async def test_other_models_get_no_declaration(self):
        sent = await self._send(ChatOpenRouter(model="z-ai/glm-5.1", api_key="sk-x"), loaded={"gh_issue"})

        assert sent.messages == self._history()
        assert [t.name for t in sent.tools] == ["tool_search", "gh_issue"]

    async def test_a_result_compaction_hid_still_gives_the_definition(self):
        old = DeferredToolsIndex([_make_tool("gh_issue", "Open an issue, as first loaded")])
        deferred = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[_make_tool("gh_issue", "Open an issue")])
        await deferred.awrap_model_call(_request(), AsyncMock())
        [inline] = inline_tool_definitions_middleware([deferred])
        *opening, result = self._history()
        result.artifact = LoadResult.artifact(old.deferred_entries())
        request = ModelRequest(
            model=ChatAnthropic(model="claude-opus-5-5", api_key="sk-ant-x"),
            messages=[HumanMessage("summary")],
            state={"loaded_tool_names": {"gh_issue"}, "messages": [*opening, result]},
            runtime=MagicMock(),
        )
        model_call = AsyncMock()

        await inline.awrap_model_call(request, model_call)

        [_, declared] = model_call.await_args.args[0].messages
        assert declared.content[0]["tool"]["definition"]["description"] == "Open an issue, as first loaded"

    async def test_nothing_loaded_sends_the_history_untouched(self):
        sent = await self._send(ChatAnthropic(model="claude-opus-5-5", api_key="sk-ant-x"))

        assert sent.messages == self._history()


class TestDispatchStrategy:
    @pytest.fixture(autouse=True)
    def settings(self, monkeypatch):
        import automation.agent.middlewares.deferred_tools as mw_module

        monkeypatch.setattr(mw_module.deferred_settings, "DISPATCH_TOOLS_MODELS", ["z-ai/glm-"])
        return mw_module.deferred_settings

    @staticmethod
    def _glm():
        return ChatOpenRouter(model="z-ai/glm-5.2", api_key="sk-x")

    @staticmethod
    def _call_tool_call(name: str, call_id: str = "c1") -> dict:
        return {"name": "call_tool", "args": {"name": name, "arguments": {}}, "id": call_id, "type": "tool_call"}

    async def _send(self, model, *, reply: AIMessage, history: list | None = None, loaded: set[str] | None = None):
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[_make_tool("gh_issue", "Open an issue")])
        request = ModelRequest(
            model=model,
            messages=history or [HumanMessage("hi")],
            system_prompt="You are DAIV.",
            tools=[],
            state={"loaded_tool_names": loaded} if loaded else {},
        )
        captured: dict = {}

        async def model_call(request):
            captured["request"] = request
            return ModelResponse(result=[reply])

        response = await middleware.awrap_model_call(request, model_call)
        return captured["request"], response

    async def test_dispatch_model_gets_a_frozen_array_with_call_tool(self):
        sent, _ = await self._send(self._glm(), reply=AIMessage("ok"), loaded={"gh_issue"})

        assert [t.name for t in sent.tools] == ["tool_search", "call_tool"]
        assert "Run a loaded tool with `call_tool`" in sent.system_prompt

    @pytest.mark.parametrize(
        "model",
        [
            pytest.param(ChatOpenRouter(model="z-ai/glm-5.2", api_key="sk-x"), id="dispatch-model"),
            pytest.param(ChatAnthropic(model="claude-opus-5-5", api_key="sk-ant-x"), id="model-off-the-list"),
        ],
    )
    async def test_call_tool_reply_is_stored_as_the_real_call_without_a_nudge(self, model):
        _, response = await self._send(
            model, reply=AIMessage(content="", tool_calls=[self._call_tool_call("gh_issue")])
        )

        [stored] = response.result
        assert stored.tool_calls[0]["name"] == "gh_issue"

    async def test_history_goes_out_as_the_call_tool_calls_the_model_made(self):
        reply = AIMessage(content="", tool_calls=[self._call_tool_call("gh_issue")])
        _, response = await self._send(self._glm(), reply=reply)
        history = [HumanMessage("hi"), *response.result, ToolMessage("done", tool_call_id="c1", name="gh_issue")]

        sent, _ = await self._send(self._glm(), history=history, reply=AIMessage("ok"))

        assert sent.messages[1].tool_calls == reply.tool_calls
        assert sent.messages[2].name == "call_tool"

    async def test_direct_call_to_an_unloaded_tool_is_nudged_towards_call_tool(self):
        reply = AIMessage(content="", tool_calls=[{"name": "gh_issue", "args": {}, "id": "d1", "type": "tool_call"}])

        _, response = await self._send(self._glm(), reply=reply)

        assert response.result[-1].content.endswith("then run it with call_tool.")

    @pytest.mark.parametrize(
        ("model", "refused"),
        [
            pytest.param(ChatOpenRouter(model="z-ai/glm-5.2", api_key="sk-x"), True, id="dispatch-model"),
            pytest.param(ChatOpenRouter(model="moonshotai/kimi-k3", api_key="sk-x"), False, id="tool-in-the-array"),
        ],
    )
    async def test_a_call_with_an_outdated_definition_is_refused_unless_the_array_has_the_live_one(
        self, model, refused
    ):
        def loaded(ticket: str) -> str:
            return ticket

        old = DeferredToolsIndex([StructuredTool.from_function(loaded, name="gh_issue", description="Open an issue")])
        middleware = DeferredToolsMiddleware(always_loaded=set(), extra_tools=[_make_tool("gh_issue", "Open an issue")])
        load = ToolMessage("Loaded.", tool_call_id="ts", artifact=LoadResult.artifact(old.deferred_entries()))
        request = ModelRequest(
            model=model,
            messages=[HumanMessage("hi")],
            state={"loaded_tool_names": {"gh_issue"}, "messages": [HumanMessage("hi"), load]},
        )
        name = "call_tool" if refused else "gh_issue"
        call = self._call_tool_call("gh_issue") if refused else {"name": name, "args": {}, "id": "c1"}

        async def model_call(request):
            return ModelResponse(result=[AIMessage(content="", tool_calls=[call])])

        response = await middleware.awrap_model_call(request, model_call)

        assert [m.text for m in response.result[1:]] == (
            [
                "Tool 'gh_issue' changed after you loaded it, so this call did not run. "
                "Call tool_search with select=['gh_issue'] first, then run it with call_tool."
            ]
            if refused
            else []
        )
        assert len(await middleware.prompt_facts(request)) == (2 if refused else 1)

    async def test_frozen_list_takes_precedence(self, monkeypatch, settings):
        monkeypatch.setattr(settings, "FROZEN_TOOLS_MODELS", ["z-ai/glm-"])

        sent, _ = await self._send(self._glm(), reply=AIMessage("ok"))

        assert [t.name for t in sent.tools] == ["tool_search"]

    async def test_embed_valve_off_disables_dispatch(self, monkeypatch, settings):
        monkeypatch.setattr(settings, "EMBED_SCHEMAS_IN_RESULTS", False)

        sent, _ = await self._send(self._glm(), reply=AIMessage("ok"), loaded={"gh_issue"})

        assert [t.name for t in sent.tools] == ["tool_search", "gh_issue"]

    async def test_other_models_never_see_call_tool(self):
        sent, _ = await self._send(ChatOpenRouter(model="moonshotai/kimi-k3", api_key="sk-x"), reply=AIMessage("ok"))

        assert [t.name for t in sent.tools] == ["tool_search"]
        assert "call_tool" not in sent.system_prompt

    async def test_undispatched_call_tool_call_gets_the_proxy_error_whatever_its_shape(self):
        from langgraph.prebuilt.tool_node import ToolCallRequest

        middleware = DeferredToolsMiddleware(always_loaded={"read_file"}, extra_tools=[])
        proxy = next(t for t in middleware.tools if t.name == "call_tool")
        call = {"name": "call_tool", "args": {"arguments": {"name": "read_file", "path": "a"}}, "id": "c1"}

        async def handler(request):
            return await request.tool.ainvoke({**request.tool_call, "type": "tool_call"})

        result = await middleware.awrap_tool_call(
            ToolCallRequest(tool_call=call, tool=proxy, state={}, runtime=None), handler
        )

        assert result.content.startswith("read_file is already in your tool list")
