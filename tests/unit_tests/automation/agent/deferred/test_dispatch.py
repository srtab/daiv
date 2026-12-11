from unittest.mock import Mock

import pytest
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool

from automation.agent.deferred.dispatch import (
    CALL_TOOL_NAME,
    DISPATCH_METADATA_KEY,
    dispatch_view,
    make_call_tool,
    record_dispatch,
)
from automation.agent.deferred.index import DeferredToolsIndex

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


class TestRecordDispatch:
    def test_valid_call_becomes_a_call_to_the_real_tool(self, index):
        recorded = record_dispatch(_call_tool_message("list_incidents", {"monitorId": 7}), index, ALWAYS_LOADED)

        [call] = recorded.tool_calls
        assert (call["name"], call["args"], call["id"]) == ("list_incidents", {"monitorId": 7}, "c1")
        assert recorded.response_metadata[DISPATCH_METADATA_KEY] == {"calls": ["c1"], "errors": {}}

    def test_arguments_sent_as_a_json_string_are_parsed(self, index):
        recorded = record_dispatch(_call_tool_message("list_incidents", '{"monitorId": 7}'), index, ALWAYS_LOADED)

        assert recorded.tool_calls[0]["args"] == {"monitorId": 7}

    @pytest.mark.parametrize(
        ("name", "arguments", "problem"),
        [
            ("nope", {}, "No deferred tool named 'nope'"),
            ("read_file", {}, "read_file is already in your tool list"),
            ("list_incidents", "not json", "`arguments` must be a JSON object"),
            ("list_incidents", {"limit": 5}, "Missing required argument(s) for list_incidents: monitorId"),
            ("list_incidents", {"monitorId": 1, "bogus": 2}, "Unknown argument(s) for list_incidents: bogus"),
        ],
    )
    def test_invalid_call_stays_a_call_tool_call_with_its_problem_recorded(self, index, name, arguments, problem):
        recorded = record_dispatch(_call_tool_message(name, arguments), index, ALWAYS_LOADED)

        assert recorded.tool_calls[0]["name"] == CALL_TOOL_NAME
        record = recorded.response_metadata[DISPATCH_METADATA_KEY]
        assert record["calls"] == []
        assert record["errors"]["c1"].startswith(problem)

    def test_other_calls_pass_through_but_the_reply_is_still_marked(self, index):
        message = AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": "a"}, "id": "r1"}])

        recorded = record_dispatch(message, index, ALWAYS_LOADED)

        assert recorded.tool_calls == message.tool_calls
        assert recorded.response_metadata[DISPATCH_METADATA_KEY] == {"calls": [], "errors": {}}

    def test_reply_without_tool_calls_is_untouched(self, index):
        message = AIMessage("done")

        assert record_dispatch(message, index, ALWAYS_LOADED) is message

    def test_raw_openai_tool_calls_follow_the_rewrite(self, index):
        message = _call_tool_message("list_incidents", {"monitorId": 7})
        message.additional_kwargs["tool_calls"] = [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": CALL_TOOL_NAME, "arguments": '{"name": "list_incidents"}'},
            }
        ]

        recorded = record_dispatch(message, index, ALWAYS_LOADED)

        assert recorded.additional_kwargs["tool_calls"][0]["function"] == {
            "name": "list_incidents",
            "arguments": '{"monitorId": 7}',
        }


class TestDispatchView:
    def test_model_sees_the_call_tool_call_it_made(self, index):
        original = _call_tool_message("list_incidents", {"monitorId": 7})
        history = [
            HumanMessage("list incidents"),
            record_dispatch(original, index, ALWAYS_LOADED),
            ToolMessage("[]", tool_call_id="c1", name="list_incidents"),
        ]

        view = dispatch_view(history)

        assert view[1].tool_calls == original.tool_calls
        assert view[2].name == CALL_TOOL_NAME
        assert history[1].tool_calls[0]["name"] == "list_incidents"

    def test_history_without_dispatch_is_unchanged(self):
        history = [
            HumanMessage("read it"),
            AIMessage(content="", tool_calls=[{"name": "read_file", "args": {}, "id": "r1"}]),
            ToolMessage("text", tool_call_id="r1", name="read_file"),
        ]

        assert dispatch_view(history) == history


class TestCallTool:
    async def test_returns_the_recorded_problem_as_a_tool_error(self, index):
        recorded = record_dispatch(_call_tool_message("nope", {}), index, ALWAYS_LOADED)
        runtime = ToolRuntime(
            state={"messages": [recorded]},
            context=Mock(),
            config={},
            stream_writer=Mock(),
            tool_call_id="c1",
            store=None,
        )

        result = await make_call_tool().ainvoke({"name": "nope", "arguments": {}, "runtime": runtime})

        assert "No deferred tool named 'nope'" in result

    def test_schema_hides_the_runtime(self):
        assert set(make_call_tool().args) == {"name", "arguments"}
