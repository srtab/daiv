from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage, ToolMessage

from automation.agent.deferred.definitions import LOADED_TOOLS_ARTIFACT_KEY, LoadedTool, LoadResult, ToolDefinition


def _definition(*parameters: str, description: str = "Read a digest.") -> ToolDefinition:
    properties = {name: {"type": "string"} for name in parameters}
    function = {"name": "rt_digest", "description": description, "parameters": {"properties": properties}}
    return ToolDefinition.of({"type": "function", "function": function})


def _requiring(*required: str, description: str = "Read a digest.") -> ToolDefinition:
    parameters = {"properties": {"a": {}, "b": {}}, "required": list(required)}
    return ToolDefinition.of({"function": {"name": "rt_digest", "description": description, "parameters": parameters}})


def _result(loaded, *, status: str = "success") -> ToolMessage:
    return ToolMessage("Loaded.", tool_call_id="ts", status=status, artifact={LOADED_TOOLS_ARTIFACT_KEY: loaded})


def _loaded(*messages, live: ToolDefinition | None) -> list[LoadedTool]:
    return LoadedTool.all_in(messages, {"rt_digest": SimpleNamespace(definition=live)} if live else {})


class TestLoadResult:
    def test_reads_what_each_successful_result_loaded(self):
        stored = _definition("ticket")
        messages = [HumanMessage("go"), _result({"rt_digest": stored.text}, status="error")]
        messages += [_result({"rt_digest": stored.text, "opaque": None}), ToolMessage("file", tool_call_id="rf")]

        assert LoadResult.all_in(messages) == [LoadResult(2, {"rt_digest": stored, "opaque": None})]

    def test_a_result_that_only_names_its_tools_has_no_definitions(self):
        assert LoadResult.all_in([_result(["rt_digest"])]) == [LoadResult(0, {"rt_digest": None})]


class TestLoadedTool:
    @pytest.mark.parametrize(
        ("live", "parameters_changed", "told"),
        [
            (_definition("ticket_id"), True, "Load it again with `tool_search` before you call it."),
            (_definition("ticket", description="Read it."), False, "The description of the `rt_digest` tool changed"),
        ],
        ids=["parameters", "description"],
    )
    def test_says_what_changed(self, live, parameters_changed, told):
        [tool] = _loaded(_result({"rt_digest": _definition("ticket").text}), live=live)

        assert tool.parameters_changed is parameters_changed
        assert told in tool.fact.statement

    def test_a_change_is_news_whatever_the_sent_prompt_recorded(self):
        [tool] = _loaded(_result({"rt_digest": _definition("ticket").text}), live=_definition("ticket_id"))

        assert tool.fact.changed_from(tool.fact.record)

    def test_an_unchanged_tool_is_no_news_when_the_sent_prompt_recorded_nothing(self):
        [tool] = _loaded(_result({"rt_digest": _definition("ticket").text}), live=_definition("ticket"))

        assert not tool.fact.changed_from(None)

    def test_only_the_last_load_counts(self):
        old, new = _definition("ticket"), _definition("ticket_id")
        [tool] = _loaded(_result({"rt_digest": old.text}), _result({"rt_digest": new.text}), live=new)

        assert not tool.changed

    def test_reordered_keys_are_not_a_change(self):
        [tool] = _loaded(_result({"rt_digest": _definition("a", "b").text}), live=_definition("b", "a"))

        assert not tool.changed

    def test_reordered_required_parameters_are_not_a_change(self):
        read = _result({"rt_digest": _requiring("a", "b").text})
        [same] = _loaded(read, live=_requiring("b", "a"))
        [described] = _loaded(read, live=_requiring("b", "a", description="Read it."))
        [optional] = _loaded(read, live=_requiring("a"))

        assert not same.changed
        assert described.changed and not described.parameters_changed
        assert optional.parameters_changed

    def test_a_removed_tool_is_left_out(self):
        assert not _loaded(_result({"rt_digest": _definition("ticket").text}), live=None)

    def test_a_tool_without_a_stored_definition_is_left_out(self):
        assert not _loaded(_result(["rt_digest"]), live=_definition("ticket"))
