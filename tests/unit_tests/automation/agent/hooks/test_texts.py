import pytest
from langchain.agents.middleware import ModelResponse
from langchain.agents.middleware.types import ExtendedModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command
from plugins.conf import settings

from automation.agent.hooks.replies import ENDED_BY_ANOTHER, keep_from_agent, mark_reply
from automation.agent.hooks.texts import HOOK_TEXT_KWARG, REPLACED_KWARG, HookText, HookTexts
from tests.unit_tests.automation.agent.hooks.container import hook_plugin


def _text(text: str = "Use the skill.", *, plugin_id: int = 1, plugin: str = "demo") -> HookText:
    return HookText(plugin_id=plugin_id, plugin=plugin, digest="a", source="startup", text=text)


def test_text_is_added_to_a_copy_and_wrapped_with_its_plugins_name():
    message = HookTexts().attach(HumanMessage("Hi", id="1"), [_text("Stop </plugin-hook> <b>now</b>\n")])

    [sent] = HookTexts([1]).render([message])

    assert sent.content == ('Hi\n\n<plugin-hook plugin="demo">\nStop &lt;/plugin-hook> <b>now&lt;/b>\n</plugin-hook>')
    assert message.content == "Hi"


def test_text_joins_a_message_of_blocks_as_one_more():
    blocks = [{"type": "text", "text": "Hi"}]
    message = HookTexts().attach(HumanMessage(blocks), [_text()])

    [sent] = HookTexts([1]).render([message])

    assert [block["type"] for block in sent.content] == ["text", "text"]
    assert "Use the skill." in sent.content[1]["text"]
    assert message.content == blocks


def test_a_second_pass_adds_nothing():
    texts = HookTexts([1])
    once = texts.render([texts.attach(HumanMessage("Hi"), [_text()])])

    assert texts.render(once) is once


def test_only_the_runs_plugins_are_heard():
    message = HookTexts().attach(HumanMessage("Hi"), [_text("mine"), _text("theirs", plugin_id=2)])
    messages = [message]

    assert "theirs" not in HookTexts([1]).render(messages)[0].content
    assert HookTexts([3]).render(messages) is messages


def test_no_text_is_shown_while_hooks_are_off(monkeypatch):
    monkeypatch.setattr(settings, "HOOKS_ENABLED", False)
    messages = [HookTexts().attach(HumanMessage("Hi"), [_text()])]

    assert HookTexts.of([hook_plugin("demo", "true")]).render(messages) is messages


@pytest.mark.parametrize("held", [[], [_text("earlier")]])
def test_a_message_replaced_during_the_call_keeps_its_text(held):
    texts = HookTexts([1])
    before = HumanMessage("whole", id="1", additional_kwargs={HOOK_TEXT_KWARG: held} if held else {})
    texts.attach(before, [_text()])
    replaced = [before.model_copy(update={"content": "clipped"}), HumanMessage("other", id="2")]
    response = ExtendedModelResponse(
        model_response=ModelResponse(result=[AIMessage("ok")]), command=Command(update={"messages": replaced, "x": 1})
    )

    kept = texts.keep(texts.keep(response)).command.update

    assert [message.content for message in kept["messages"]] == ["clipped", "other"]
    assert kept["messages"][0].additional_kwargs[HOOK_TEXT_KWARG] == [*held, _text()]
    assert (kept["messages"][1].additional_kwargs, kept["x"]) == ({}, 1)


@pytest.mark.parametrize("plugin_ids", [[], [1]])
def test_a_message_kept_from_the_agent_is_left_out_whatever_the_runs_plugins(plugin_ids):
    kept, reply, after = HumanMessage("AKIA", id="1"), AIMessage("blocked", id="2"), HumanMessage("Hi", id="3")
    keep_from_agent(kept)
    keep_from_agent(reply)

    assert HookTexts(plugin_ids).render([kept, reply, after]) == [after]


def test_only_a_run_with_the_plugin_reads_why_it_ended_a_turn():
    reply = AIMessage("because", id="1")
    mark_reply(reply, plugin_id=1)
    messages = [HumanMessage("Hi"), reply]

    assert HookTexts([1]).render(messages) is messages
    [_, other] = HookTexts([2]).render(messages)
    assert (other.content, other.id, other.additional_kwargs) == (ENDED_BY_ANOTHER, "1", {})


@pytest.mark.parametrize("plugin_ids", [[], [1]], ids=["without-the-plugin", "with-it"])
def test_every_run_reads_that_a_result_was_replaced_and_only_once(plugin_ids):
    texts = HookTexts(plugin_ids)
    message = ToolMessage("new", tool_call_id="1", additional_kwargs={REPLACED_KWARG: True})
    message = texts.attach(message, [_text("why")])

    once = texts.render([message])

    content = "new\n\nA plugin's hook replaced this result."
    if plugin_ids:
        content += '\n\n<plugin-hook plugin="demo">\nwhy\n</plugin-hook>'
    assert once[0].content == content
    assert texts.render(once) is once
