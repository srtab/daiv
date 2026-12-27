import pytest
from langchain.agents.middleware import ModelRequest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import SystemMessage
from langchain_core.tools import StructuredTool

from automation.agent.sent_prompt import SENT_PROMPT_KEY, Fact, LinesFact, SentPrompt

CACHED = {"type": "ephemeral"}


def _tool(name: str, description: str = "v1", *, optional: bool = False) -> StructuredTool:
    def query(q: str) -> str:
        return q

    def maybe(q: str = "") -> str:
        return q

    return StructuredTool.from_function(func=maybe if optional else query, name=name, description=description)


def _request(system: list[dict], tools: list, **state) -> ModelRequest:
    return ModelRequest(
        model=GenericFakeChatModel(messages=iter([])),
        messages=[],
        system_message=SystemMessage(content=system),
        tools=tools,
        state=state,
    )


def _sent(tools: list, *system: str) -> str:
    request = _request([{"type": "text", "text": text} for text in system or ("old",)], tools)
    return SentPrompt.of(request, [], model_guidance="", mentions=frozenset()).dump()


def test_a_replay_sends_the_kept_text_and_keeps_the_requests_cache_breakpoints():
    first = _request([{"type": "text", "text": "a", "cache_control": CACHED}, {"type": "text", "text": "old"}], [])
    later = [{"type": "text", "text": "a"}, {"type": "text", "text": "new", "cache_control": CACHED}]

    request = _request(
        later, [], **{SENT_PROMPT_KEY: SentPrompt.of(first, [], model_guidance="", mentions=frozenset()).dump()}
    )
    replayed = SentPrompt.for_request(request, model_guidance="").replay(request)

    assert replayed.system_message.content == [
        {"type": "text", "text": "a"},
        {"type": "text", "text": "old", "cache_control": CACHED},
    ]


def test_a_replay_keeps_the_tools_text_and_order_and_leaves_the_loaded_deferred_tools_last():
    state = {SENT_PROMPT_KEY: _sent([_tool("bash"), _tool("task")]), "loaded_tool_names": {"web_fetch"}}
    tools = [_tool("web_fetch", "v9"), _tool("task", "v2"), _tool("bash")]

    request = _request([{"type": "text", "text": "new"}], tools, **state)
    replayed = SentPrompt.for_request(request, model_guidance="").replay(request)

    assert [(tool.name, tool.description) for tool in replayed.tools] == [
        ("bash", "v1"),
        ("task", "v1"),
        ("web_fetch", "v9"),
    ]
    assert tools[1].description == "v2"


@pytest.mark.parametrize(
    "tools",
    [[_tool("bash")], [_tool("bash"), _tool("task"), _tool("ask")], [_tool("bash"), _tool("task", optional=True)]],
    ids=["removed", "added", "other-parameters"],
)
def test_a_prompt_does_not_outlive_the_tools_it_was_sent_with(tools):
    state = {SENT_PROMPT_KEY: _sent([_tool("bash"), _tool("task")])}

    assert SentPrompt.for_request(_request([], tools, **state), model_guidance="") is None


def test_a_prompt_outlives_a_reordering_of_its_tools_required_parameters():
    def tool(*required: str) -> StructuredTool:
        schema = {"type": "object", "properties": {"a": {}, "b": {}}, "required": list(required)}
        return StructuredTool(name="acme", description="v1", args_schema=schema, func=lambda **kwargs: "ok")

    state = {SENT_PROMPT_KEY: _sent([tool("a", "b")])}

    assert SentPrompt.for_request(_request([], [tool("b", "a")], **state), model_guidance="") is not None
    assert SentPrompt.for_request(_request([], [tool("a")], **state), model_guidance="") is None


def test_a_lines_fact_is_announced_as_the_lines_that_differ():
    fact = LinesFact(key="memory", value="# Facts\n\n- two\n- one\n- three", statement="The memory")

    text = fact.announcement("# Facts\n- one\n- gone\n- two")

    assert text.endswith("Added:\n- three\nRemoved:\n- gone")
    assert fact.changed_from("# Facts\n- one\n- gone\n- two")
    assert not fact.changed_from("- one\n- two\n- three\n# Facts")
    assert "is again as the system prompt" in fact.announcement(fact.record)


def test_a_fact_is_kept_as_a_digest_of_its_value():
    fact = Fact(key="instructions", value="long text", statement="It changed.")

    assert "long text" not in fact.record
    assert not fact.changed_from(fact.record)
    assert fact.changed_from(None)
