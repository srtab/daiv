import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool

from automation.agent.deferred.call_tool import CALL_TOOL_NAME, called_tool
from automation.agent.deferred.definitions import LOADED_TOOLS_ARTIFACT_KEY
from automation.agent.deferred.dispatch import (
    DISPATCH_CALL_HINT,
    DISPATCH_METADATA_KEY,
    dispatch_view,
    make_call_tool,
    record_dispatch,
)
from automation.agent.deferred.index import DeferredToolsIndex
from automation.agent.deferred.search_tool import DIRECT_CALL_HINT

ALWAYS_LOADED = {"read_file", "tool_search"}


def _incidents_tool() -> StructuredTool:
    return StructuredTool(
        name="list_incidents",
        description="List incidents.",
        args_schema={
            "type": "object",
            "properties": {"monitorId": {"type": "integer"}, "limit": {"type": "integer"}},
            "required": ["monitorId"],
            "additionalProperties": False,
        },
    )


@pytest.fixture
def index() -> DeferredToolsIndex:
    return DeferredToolsIndex([_incidents_tool()])


def _call_tool_message(name: object, arguments: object, call_id: str = "c1") -> AIMessage:
    return AIMessage(
        content="", tool_calls=[{"name": CALL_TOOL_NAME, "args": {"name": name, "arguments": arguments}, "id": call_id}]
    )


def _record(message: AIMessage, index: DeferredToolsIndex) -> AIMessage:
    return record_dispatch(message, index, ALWAYS_LOADED)


class TestRecordDispatch:
    @pytest.mark.parametrize("arguments", [{"monitorId": 7}, '{"monitorId": 7}'], ids=["object", "json-string"])
    def test_valid_call_becomes_a_call_to_the_real_tool(self, index, arguments):
        recorded = _record(_call_tool_message("list_incidents", arguments), index)

        [call] = recorded.tool_calls
        assert (call["name"], call["args"], call["id"]) == ("list_incidents", {"monitorId": 7}, "c1")
        assert recorded.response_metadata[DISPATCH_METADATA_KEY] == ["c1"]

    @pytest.mark.parametrize(
        ("name", "arguments"),
        [
            ("nope", {}),
            ("read_file", {}),
            (" ", {}),
            ("list_incidents", "not json"),
            ("list_incidents", '{"monitorId": NaN}'),
            ("list_incidents", ""),
            ("list_incidents", []),
            ("list_incidents", 0),
            ("list_incidents", {"limit": 5}),
            ("list_incidents", {"monitorId": 1, "bogus": 2}),
        ],
    )
    def test_invalid_call_is_left_alone(self, index, name, arguments):
        message = _call_tool_message(name, arguments)

        assert _record(message, index) is message

    def test_reply_without_call_tool_is_untouched(self, index):
        message = AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": "a"}, "id": "r1"}])

        assert _record(message, index) is message

    def test_raw_openai_tool_calls_follow_the_rewrite(self, index):
        message = _call_tool_message("list_incidents", {"monitorId": 7})
        message.additional_kwargs["tool_calls"] = [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": CALL_TOOL_NAME, "arguments": '{"name": "list_incidents"}'},
            }
        ]

        recorded = _record(message, index)

        assert recorded.additional_kwargs["tool_calls"][0]["function"] == {
            "name": "list_incidents",
            "arguments": '{"monitorId": 7}',
        }


class TestContentBlocks:
    CALL_ARGS = {"name": "list_incidents", "arguments": {"monitorId": 7}}

    @pytest.mark.parametrize(
        ("block", "real_block"),
        [
            pytest.param(
                {"type": "tool_use", "id": "c1", "name": CALL_TOOL_NAME, "input": CALL_ARGS},
                {"type": "tool_use", "id": "c1", "name": "list_incidents", "input": {"monitorId": 7}},
                id="anthropic-tool-use",
            ),
            pytest.param(
                {"type": "tool_call", "id": "c1", "name": CALL_TOOL_NAME, "args": CALL_ARGS},
                {"type": "tool_call", "id": "c1", "name": "list_incidents", "args": {"monitorId": 7}},
                id="standard-tool-call",
            ),
            pytest.param(
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "c1",
                    "name": CALL_TOOL_NAME,
                    "arguments": json.dumps(CALL_ARGS),
                },
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "c1",
                    "name": "list_incidents",
                    "arguments": '{"monitorId": 7}',
                },
                id="responses-function-call",
            ),
        ],
    )
    def test_blocks_follow_the_rewrite_and_the_view_restores_them(self, index, block, real_block):
        original = AIMessage(
            content=[{"type": "text", "text": "Listing."}, block],
            tool_calls=[{"name": CALL_TOOL_NAME, "args": self.CALL_ARGS, "id": "c1"}],
        )

        recorded = _record(original, index)
        [view] = dispatch_view([recorded])

        assert recorded.content == [{"type": "text", "text": "Listing."}, real_block]
        assert view.content == original.content
        assert view.tool_calls == original.tool_calls


class TestDispatchView:
    def test_model_sees_the_call_tool_call_it_made(self, index):
        original = _call_tool_message("list_incidents", {"monitorId": 7})
        history = [
            HumanMessage("list incidents"),
            _record(original, index),
            ToolMessage("[]", tool_call_id="c1", name="list_incidents"),
        ]

        view = dispatch_view(history)

        assert view[1].tool_calls == original.tool_calls
        assert view[2].name == CALL_TOOL_NAME
        assert history[1].tool_calls[0]["name"] == "list_incidents"

    def test_tool_search_results_are_worded_for_call_tool(self):
        rest = "\n\n<functions>\n</functions>"
        result = ToolMessage(
            f"Loaded 1 tool(s). Their full schemas follow — {DIRECT_CALL_HINT}.{rest}",
            tool_call_id="s1",
            artifact={LOADED_TOOLS_ARTIFACT_KEY: ["list_incidents"]},
        )

        [view] = dispatch_view([result])

        assert view.content == f"Loaded 1 tool(s). Their full schemas follow — {DISPATCH_CALL_HINT}.{rest}"
        assert result.content.startswith("Loaded 1 tool(s). Their full schemas follow — call them directly by name.")

    def test_history_without_dispatch_is_unchanged(self):
        history = [
            HumanMessage("read it"),
            AIMessage(content="", tool_calls=[{"name": "read_file", "args": {}, "id": "r1"}]),
            ToolMessage("text", tool_call_id="r1", name="read_file"),
        ]

        assert dispatch_view(history) == history


class TestCallTool:
    @pytest.mark.parametrize(
        ("args", "problem"),
        [
            ({"name": "nope", "arguments": {}}, "No deferred tool named 'nope'"),
            ({"name": "read_file", "arguments": {}}, "read_file is already in your tool list"),
            ({"name": "list_incidents"}, "Missing required argument(s) for list_incidents: monitorId"),
            (
                {"name": "list_incidents", "arguments": {"monitorId": 1, "bogus": 2}},
                "Unknown argument(s) for list_incidents: bogus",
            ),
            ({"arguments": {"monitorId": 1}}, "Pass the exact `name`"),
            ({"name": "list_incidents", "arguments": [1]}, "`arguments` must be a JSON object"),
            ({"name": "list_incidents", "arguments": "not json"}, "`arguments` must be a JSON object"),
            ({"arguments": {"name": "read_file", "path": "a"}}, "read_file is already in your tool list"),
        ],
    )
    async def test_returns_why_the_call_was_not_dispatched(self, index, args, problem):
        call_tool = make_call_tool(lambda: index, ALWAYS_LOADED)

        result = await call_tool.ainvoke(args)

        assert result.startswith(problem)


class TestCalledTool:
    @pytest.mark.parametrize(
        ("name", "args", "expected"),
        [
            ("call_tool", {"name": "gitlab", "arguments": {"iid": 3}}, ("gitlab", {"iid": 3})),
            ("call_tool", '{"name": "gitlab", "arguments": "{\\"iid\\": 3}"}', ("gitlab", {"iid": 3})),
            ("call_tool", {"name": "gitlab"}, ("gitlab", {})),
            ("call_tool", {"name": "gitlab", "iid": 3}, ("gitlab", {"iid": 3})),
            ("call_tool", {"name": "gitlab", "arguments": None}, ("gitlab", {})),
            ("call_tool", {"name": 3}, ("call_tool", {"name": 3})),
            ("call_tool", '{"nam', ("call_tool", '{"nam')),
            ("call_tool", {"arguments": {"iid": 3, "name": "gitlab"}}, ("gitlab", {"iid": 3})),
            ("call_tool", {"arguments": {"name": "gitlab", "arguments": {"iid": 3}}}, ("gitlab", {"iid": 3})),
            ("call_tool", {"arguments": '{"name": "gitlab", "arguments": {"iid": 3}}'}, ("gitlab", {"iid": 3})),
            ("call_tool", {"name": " ", "arguments": {"name": "gitlab"}}, ("gitlab", {})),
            ("call_tool", {"name": "issues", "arguments": {"name": "bug"}}, ("issues", {"name": "bug"})),
            ("call_tool", {"arguments": {"iid": 3}}, ("call_tool", {"arguments": {"iid": 3}})),
            ("read_file", {"name": "x"}, ("read_file", {"name": "x"})),
        ],
    )
    def test_unwraps_only_a_call_tool_call_that_names_a_tool(self, name, args, expected):
        assert called_tool(name, args) == expected
