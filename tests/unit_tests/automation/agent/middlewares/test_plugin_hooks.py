"""The hooks of a session's plugins in the real agent, on a scripted model; the hooks run in a local ``sh``."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from memory.transcript import serialize_transcript
from plugins.conf import settings
from sessions.archive import archivable_values
from sessions.turns import build_turns

from automation.agent.hooks.runner import HookRunner
from automation.agent.hooks.texts import HOOK_TEXT_KWARG, HookTexts
from automation.agent.middlewares.plugin_hooks import PluginHooksMiddleware, session_hooks_without
from codebase.base import Scope
from tests.unit_tests.automation.agent.agent_session import AgentSession, assert_same_prefix
from tests.unit_tests.automation.agent.hooks.container import HookContainer, hook_plugin
from tests.unit_tests.conftest import FakeWorkspace

SAY_SOURCE = """printf 'started by '; sed 's/.*"source": "\\([a-z]*\\)".*/\\1/'"""


@pytest.fixture
def container(tmp_path) -> HookContainer:
    return HookContainer(tmp_path / "workspace")


@pytest.fixture
def session(tmp_path, container) -> AgentSession:
    return AgentSession(tmp_path)


@pytest.fixture
def runs(container) -> dict:
    """What a run with the plugin ``demo``, whose hook says why it ran, is given."""
    return {"plugins": [hook_plugin("demo", SAY_SOURCE)], "hooks": HookRunner(container)}


async def test_the_text_of_the_first_run_is_in_every_later_request_and_nowhere_else(session, container, runs):
    [first] = await session.run("one", **runs)
    [second] = await session.run("two", **runs)

    assert first.messages[-1].content == ('one\n\n<plugin-hook plugin="demo">\nstarted by startup\n</plugin-hook>')
    assert_same_prefix(first, second)
    assert second.messages[-1].content == "two"
    assert "started by" not in first.system
    assert len(container.commands) == 1
    assert [message.content for message in session.state["messages"]] == ["one", "ok", "two", "ok"]


async def test_a_run_without_hooks_sends_what_the_same_run_with_them_does_but_their_text(session, tmp_path, runs):
    [without] = await AgentSession(tmp_path / "other").run("one", plugins=runs["plugins"])
    [hooked] = await session.run("one", **runs)

    assert (hooked.system, hooked.tools) == (without.system, without.tools)
    assert [message.content for message in without.messages[1:]] == ["one"]


async def test_a_plugin_installed_later_starts_at_its_first_run(session, container, runs):
    await session.run("one")
    [second] = await session.run("two", **runs)

    assert second.messages[1].content == "one"
    assert "started by startup" in second.messages[-1].content


async def test_what_follows_a_clear_is_a_clear(session, container, runs):
    await session.run("one", **runs)
    assert await session.run("@daiv /clear", **runs, scope=Scope.ISSUE) == []
    assert len(container.commands) == 1
    [after] = await session.run("two", **runs)
    await session.run("three", **runs)

    assert "started by clear" in after.messages[-1].content
    assert "started by startup" not in after.sent
    assert len(container.commands) == 2


async def test_a_plugin_installed_after_the_first_run_since_a_clear_starts_up(session, runs):
    await session.run("one")
    await session.run("@daiv /clear", scope=Scope.ISSUE)
    await session.run("two")
    [third] = await session.run("three", **runs)

    assert "started by startup" in third.messages[-1].content


async def test_a_clear_is_kept_for_hooks_that_never_started(session, container, runs, monkeypatch):
    monkeypatch.setattr(HookRunner, "BUSY_SECONDS", 0)
    await session.run("one", **runs)
    await session.run("@daiv /clear", **runs, scope=Scope.ISSUE)
    container.busy = 1
    await session.run("two", **runs)
    await session.run("three", unplaced_plugins=runs["plugins"], hooks=runs["hooks"])
    [fourth] = await session.run("four", **runs)

    assert "started by clear" in fourth.messages[-1].content


@pytest.mark.parametrize("source", ["startup", "clear"])
async def test_hooks_whose_message_left_the_session_run_again(session, container, runs, source):
    async def take_back(agent):
        state = (await agent.aget_state(session.config)).values
        message_id = state["messages"][-1].id
        await agent.aupdate_state(
            session.config, {"messages": [RemoveMessage(id=message_id)], **session_hooks_without(state, [message_id])}
        )

    if source == "clear":
        await session.run("one", **runs)
        await session.run("@daiv /clear", **runs, scope=Scope.ISSUE)
    with pytest.raises(RuntimeError):
        await session.run("two", **runs, replies=())
    ran = len(container.commands)
    [after] = await session.run("three", **runs, before=take_back)

    assert f"started by {source}" in after.messages[-1].content
    assert len(container.commands) == ran + 1


async def test_a_message_without_hook_text_leaves_the_hooks_record_alone(session, runs):
    await session.run("one", **runs)
    await session.run("two", **runs)

    assert session_hooks_without(session.state, [session.state["messages"][2].id]) == {}


async def test_a_hook_gets_the_thread_and_its_log_line_the_run(session, container, caplog):
    with caplog.at_level(logging.INFO, logger="daiv.agent"):
        [call] = await session.run(
            "one", plugins=[hook_plugin("demo", "printf 'got '; cat")], hooks=HookRunner(container), run_id="run-7"
        )

    assert f'"session_id": "{session.config["configurable"]["thread_id"]}"' in call.messages[-1].content
    assert "Hook ran: run=run-7 plugin=1 " in caplog.text


async def test_the_text_is_neither_on_the_page_nor_in_what_memory_reads(session, runs):
    [call] = await session.run("one", **runs)
    messages = session.state["messages"]

    assert "started by" in call.sent
    for shown in (json.dumps(build_turns(messages), default=str), serialize_transcript(messages)):
        assert "one" in shown
        assert "started by" not in shown
        assert HOOK_TEXT_KWARG not in shown


async def test_the_text_alone_can_make_a_session_compact(tmp_path, container, monkeypatch):
    plugin = hook_plugin("demo", {"command": "head -c 8000 /dev/zero | tr '\\0' x", "matcher": "startup"})
    counts = []

    def count(*args, **kwargs) -> int:
        counts.append(count_tokens_approximately(*args, **kwargs))
        return counts[-1]

    monkeypatch.setattr("automation.agent.middlewares.summarization.count_tokens_approximately", count)
    measured = AgentSession(tmp_path / "measured")
    await measured.run("one")
    await measured.run("two")
    limit = max(counts) + 1000
    monkeypatch.setattr(
        "automation.agent.middlewares.summarization.compute_summarization_defaults",
        lambda model: {"trigger": ("tokens", limit), "keep": ("messages", 1), "truncate_args_settings": None},
    )

    calls = {}
    for name, hooked in (("without", {}), ("with", {"plugins": [plugin], "hooks": HookRunner(container)})):
        session = AgentSession(tmp_path / name)
        await session.run("one", **hooked)
        calls[name] = await session.run("two", **hooked, replies=[AIMessage("The summary."), AIMessage("ok")])

    assert len(calls["without"]) == 1
    [_summary, after] = calls["with"]
    assert "The summary." in after.messages[1].content


async def test_a_compaction_is_followed_by_compact_once(session, container, runs):
    await session.run("one", **runs)
    summary, after = await session.run(
        "two", **runs, compact_over=3, replies=[AIMessage("The summary."), AIMessage("ok")]
    )
    [later] = await session.run("three", **runs)

    assert "started by startup" in summary.sent
    assert "started by compact" not in summary.sent
    assert "The summary." in after.messages[1].content
    assert after.messages[-1].content.startswith('two\n\n<plugin-hook plugin="demo">\nstarted by compact')
    assert_same_prefix(after, later)
    assert len(container.commands) == 2
    [history] = (container.workspace / "conversation_history").iterdir()
    assert "one" in history.read_text()
    assert "started by" not in history.read_text()


async def test_a_plugin_that_was_away_during_a_compaction_hears_of_it(session, container, runs):
    await session.run("one", **runs)
    await session.run("two", compact_over=3, replies=[AIMessage("The summary."), AIMessage("ok")])
    [back] = await session.run("three", **runs)

    assert "started by compact" in back.messages[-1].content


async def test_another_person_is_not_shown_the_text(session, container, runs):
    [mine] = await session.run("one", **runs, person=1)
    [theirs] = await session.run("two", person=2)
    [mine_again] = await session.run("three", **runs, person=1)

    assert ["started by" in call.sent for call in (mine, theirs, mine_again)] == [True, False, True]
    assert mine_again.messages[1].content == mine.messages[1].content
    assert len(container.commands) == 1


async def test_nothing_runs_or_is_shown_while_the_switch_is_off(session, container, runs, monkeypatch):
    await session.run("one", **runs)
    monkeypatch.setattr(settings, "HOOKS_ENABLED", False)
    [off] = await session.run("two", **runs)

    assert "started by" not in off.sent
    assert len(container.commands) == 1


async def test_hooks_that_never_started_are_asked_again_by_a_later_run(session, container, runs, monkeypatch):
    monkeypatch.setattr(HookRunner, "BUSY_SECONDS", 0)
    container.busy = 1
    [first] = await session.run("one", **runs)
    [second] = await session.run("two", **runs)

    assert "started by" not in first.sent
    assert "started by startup" in second.messages[-1].content


async def test_a_restored_session_does_not_start_again(session, container, runs):
    await session.run("one", **runs)

    assert archivable_values(session.state)["session_hooks"] == {"cleared": False, "plugins": {"1": ""}}


class TestAfterCompaction:
    """What the wrapper of a model call sees between two attempts at one request."""

    async def _attempt(self, middleware, messages: list, state: dict) -> tuple[list, dict]:
        request = ModelRequest(
            model=FakeListChatModel(responses=["ok"]),
            messages=messages,
            state=state,
            runtime=SimpleNamespace(context=SimpleNamespace(run_id="run-1")),
        )
        sent: list = []

        async def handler(request: ModelRequest) -> ModelResponse:
            sent.extend(request.messages)
            return ModelResponse(result=[AIMessage("ok")])

        response = await middleware.awrap_model_call(request, handler)
        return sent, response.command.update

    async def test_a_second_attempt_sends_the_same_text_and_asks_no_hook_again(self, container, runs):
        plugins = SimpleNamespace(placed=tuple(runs["plugins"]), unplaced=())
        workspace = FakeWorkspace(plugins=plugins, hooks=runs["hooks"])
        middleware = PluginHooksMiddleware(workspace=workspace, texts=HookTexts.of(runs["plugins"]))
        summary = HumanMessage("Summary", id="s", additional_kwargs={"lc_source": "summarization"})
        whole = ToolMessage("a long result", tool_call_id="c", id="t")
        record = {"cleared": False, "plugins": {"1": ""}}
        state = {"messages": [HumanMessage("one", id="h"), whole], "session_hooks": record}

        first, _ = await self._attempt(middleware, [summary, whole], state)
        clipped = whole.model_copy(update={"content": "clipped"})
        second, update = await self._attempt(middleware, [summary, clipped], state)

        assert len(container.commands) == 1
        block = first[-1].content.removeprefix("a long result")
        assert "started by compact" in block
        assert second[-1].content == f"clipped{block}"
        [kept] = update["messages"]
        assert (kept.id, kept.content, len(kept.additional_kwargs[HOOK_TEXT_KWARG])) == ("t", "a long result", 1)
