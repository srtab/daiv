"""The hooks of a session's plugins in the real agent, on a scripted model; the hooks run in a local ``sh``."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from ag_ui.core.events import BaseEvent, EventType
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langgraph.types import Command
from memory.transcript import serialize_transcript
from plugins.conf import settings
from sessions.archive import archivable_values
from sessions.turns import build_turns

from automation.agent.constants import CODE_REVIEW_DETECTOR_NAMES
from automation.agent.deferred.conf import settings as deferred_settings
from automation.agent.events import ASSISTANT_MESSAGE_EVENT
from automation.agent.hooks.replies import ENDED_BY_ANOTHER, PromptHooksNeverStartedError, hook_reply
from automation.agent.hooks.runner import HookOutcome, HookRunner
from automation.agent.hooks.texts import HOOK_TEXT_KWARG, RESULT_REPLACED, HookTexts
from automation.agent.memory_marks import is_left_out_of_memory
from automation.agent.middlewares.plugin_hooks import PluginHooksMiddleware, ToolHooksMiddleware, session_hooks_without
from automation.agent.questions import QUESTION_DELIVERED, pending_question
from automation.agent.synthetic import ISSUE_CONTEXT_KIND, synthetic_message
from automation.agent.utils import final_assistant_text
from automation.signals import message_blocked
from codebase.base import Scope
from tests.unit_tests.automation.agent.agent_session import AgentSession, assert_same_prefix, mcp_tool
from tests.unit_tests.automation.agent.hooks.container import (
    HookContainer,
    hook_plugin,
    prompt_hook,
    result_answer,
    result_hook,
    status_error,
    tool_answer,
    tool_hook,
)
from tests.unit_tests.conftest import FakeWorkspace, disabled_catalog, folder_catalog, write_skill
from tests.unit_tests.plugins.helpers import plugin_json, read
from tests.unit_tests.translation_stub import catalog, shipped

if TYPE_CHECKING:
    from langchain_core.tools import StructuredTool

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


@pytest.mark.parametrize("session_hooks", [(), ("echo session",)], ids=["prompt-hook-only", "both-hooks"])
async def test_a_prompt_hooks_text_leaves_the_session_hooks_record_alone(session, container, session_hooks):
    plugin = hook_plugin("demo", *session_hooks, prompt_hook("echo prompt"))
    await session.run("one", plugins=[plugin], hooks=HookRunner(container))
    await session.run("two", plugins=[plugin], hooks=HookRunner(container))

    second = session.state["messages"][2]
    assert [text["text"].strip() for text in second.additional_kwargs[HOOK_TEXT_KWARG]] == ["prompt"]
    assert session_hooks_without(session.state, [second.id]) == {}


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


NO_KEYS = "if grep -q AKIA; then echo 'No keys, please' >&2; exit 2; fi; echo checked"
END = """echo '{"continue": false, "stopReason": "Enough for today", "hookSpecificOutput": """ + (
    """{"hookEventName": "UserPromptSubmit", "additionalContext": "quota used"}}'"""
)
BLOCKED = "`guard` blocked this message:\n\n```text\nNo keys, please\n```"
WITH_KEY = "Use AKIA123"


@pytest.fixture
def blocked_signals():
    received = []

    def receive(sender, **kwargs):
        received.append((kwargs["plugin_ids"], kwargs["run_id"]))

    message_blocked.connect(receive)
    yield received
    message_blocked.disconnect(receive)


class TestPromptHooks:
    @pytest.fixture
    def guarded(self, container) -> dict:
        return {"plugins": [hook_plugin("guard", prompt_hook(NO_KEYS))], "hooks": HookRunner(container)}

    @staticmethod
    def _replies(session) -> list[str]:
        return [message.content for message in session.state["messages"] if message.type == "ai"]

    @staticmethod
    async def _interrupted(session, container, prompt: str, **run) -> None:
        """A run that ends while its hooks run."""
        container.error = RuntimeError("stopped")
        with pytest.raises(RuntimeError, match="stopped"):
            await session.run(prompt, **run)
        container.error = None

    async def test_text_goes_with_every_message_to_this_run_and_later_ones(self, session, container, guarded):
        [first] = await session.run("one", **guarded)
        [second] = await session.run("two", **guarded)

        assert first.messages[-1].content == 'one\n\n<plugin-hook plugin="guard">\nchecked\n</plugin-hook>'
        assert_same_prefix(first, second)
        assert "checked" in second.messages[-1].content
        assert len(container.commands) == 2
        shown = json.dumps(build_turns(session.state["messages"]), default=str)
        assert "checked" not in shown + serialize_transcript(session.state["messages"])

    async def test_they_run_once_a_run_after_the_session_hooks(self, session, container):
        plugin = hook_plugin("demo", "echo session", prompt_hook("echo prompt"))
        search = AIMessage("", tool_calls=[{"name": "mcp_a", "args": {"query": "x"}, "id": "c"}])

        [call, _again] = await session.run(
            "one", plugins=[plugin], hooks=HookRunner(container), replies=[search, AIMessage("ok")]
        )

        content = call.messages[-1].content
        assert content.index("\nsession\n") < content.index("\nprompt\n")
        assert [event["hook_event_name"] for event in container.events] == ["SessionStart", "UserPromptSubmit"]

    async def test_a_slash_command_is_not_checked(self, session, container):
        plugin = hook_plugin("guard", prompt_hook("exit 2"))

        assert await session.run("@daiv /help", plugins=[plugin], hooks=HookRunner(container), scope=Scope.ISSUE) == []

        assert container.commands == []
        assert hook_reply(session.state["messages"][-1]) is None

    async def test_the_hook_reads_the_message_without_its_senders(self, session, container):
        plugin = hook_plugin("demo", prompt_hook("""sed 's/.*"prompt": /got /'"""))

        [call] = await session.run(
            "bob mentioned you:\n> Fix it", unsigned="Fix it", plugins=[plugin], hooks=HookRunner(container)
        )

        assert 'got "Fix it"}' in call.messages[-1].content

    async def test_what_daiv_adds_beside_the_message_is_neither_checked_nor_blocked(self, session, container, guarded):
        issue = synthetic_message(f"The issue says: {WITH_KEY}", kind=ISSUE_CONTEXT_KIND)

        [call] = await session.run("Fix it", **guarded, ahead=[issue])

        assert [event["prompt"] for event in container.events] == ["Fix it"]
        assert WITH_KEY in call.sent

    @pytest.mark.parametrize("command", [NO_KEYS, END], ids=["blocked", "ended"])
    async def test_a_reply_is_streamed_under_the_id_it_is_saved_with(
        self, session, container, emit_custom_event, command
    ):
        plugin = hook_plugin("guard", prompt_hook(command))

        await session.run(WITH_KEY, plugins=[plugin], hooks=HookRunner(container))

        name, payload = emit_custom_event.await_args.args
        reply = session.state["messages"][-1]
        assert name == ASSISTANT_MESSAGE_EVENT
        assert (payload["message"], payload["message_id"]) == (reply.content, reply.id)

    @pytest.mark.parametrize(("scope", "translated"), [(Scope.ISSUE, True), (Scope.GLOBAL, False)])
    async def test_a_reply_is_in_the_instance_default_on_the_platform_and_in_english_in_web_chat(
        self, session, guarded, portuguese_default, scope, translated
    ):
        entries, line = shipped("automation"), "`%(plugin)s` blocked this message:"

        with catalog(entries, code="pt"):
            await session.run(WITH_KEY, **guarded, scope=scope)

        assert entries[line] != line
        expected = (entries[line] if translated else line) % {"plugin": "guard"}
        assert self._replies(session)[-1].startswith(f"{expected}\n")

    @pytest.mark.parametrize("switched_off", [False, True])
    @pytest.mark.parametrize("with_plugin", [True, False])
    async def test_no_later_agent_reads_a_blocked_message(
        self, session, container, guarded, monkeypatch, with_plugin, switched_off
    ):
        assert await session.run(WITH_KEY, **guarded) == []
        assert self._replies(session) == [BLOCKED]
        monkeypatch.setattr(settings, "HOOKS_ENABLED", not switched_off)
        [after] = await session.run("What did I say?", **(guarded if with_plugin else {}))

        assert "AKIA" not in after.sent
        assert "No keys" not in after.sent
        assert len(after.messages) == 2

    async def test_a_blocked_message_stays_on_the_page_and_out_of_memory(self, session, guarded):
        await session.run(WITH_KEY, **guarded)
        messages = session.state["messages"]

        page = json.dumps(build_turns(messages), default=str)
        assert ("AKIA" in page, "No keys" in page) == (True, True)
        memory = serialize_transcript(messages)
        assert ("AKIA" in memory, "No keys" in memory) == (False, False)
        assert final_assistant_text(messages) is None

    async def test_a_compaction_reads_and_saves_nothing_of_a_block(self, session, container, guarded):
        await session.run("one", **guarded)
        await session.run(WITH_KEY, **guarded)
        summary, after = await session.run(
            "two", **guarded, compact_over=3, replies=[AIMessage("The summary."), AIMessage("ok")]
        )

        [history] = (container.workspace / "conversation_history").iterdir()
        for text in (summary.sent, after.sent, history.read_text()):
            assert "AKIA" not in text
            assert "No keys" not in text
        assert "one" in history.read_text()

    async def test_session_hooks_beside_a_block_run_again(self, session, container):
        plugin = hook_plugin("guard", SAY_SOURCE, prompt_hook(NO_KEYS))
        hooked = {"plugins": [plugin], "hooks": HookRunner(container)}

        await session.run(WITH_KEY, **hooked)
        assert not session.state.get("session_hooks")
        [after] = await session.run("two", **hooked)

        assert "started by startup" in after.messages[-1].content

    async def test_a_message_sent_again_in_place_of_a_blocked_one_is_checked_again(self, session, container, guarded):
        await session.run(WITH_KEY, **guarded, message_id="m")
        await session.run("Still AKIA", **guarded, message_id="m")
        assert self._replies(session) == [BLOCKED] * 2
        await session.run("Clean", **guarded, message_id="m")

        assert len(container.commands) == 3
        assert "checked" in str(session.state["messages"][0].additional_kwargs[HOOK_TEXT_KWARG])

    async def test_a_message_an_interrupted_run_left_is_checked_with_the_next(self, session, container, guarded):
        await self._interrupted(session, container, f"bob said:\n> {WITH_KEY}", unsigned=WITH_KEY, **guarded)

        assert await session.run("Clean", **guarded) == []
        assert [event["prompt"] for event in container.events] == [WITH_KEY, f"{WITH_KEY}\n\nClean"]
        assert self._replies(session) == [BLOCKED]
        [after] = await session.run("What did we say?", **guarded)

        assert "AKIA" not in after.sent
        assert "Clean" not in after.sent
        assert len(after.messages) == 2

    async def test_a_blocked_message_sent_again_to_an_interrupted_run_is_checked_with_the_next(
        self, session, container, guarded
    ):
        await session.run(WITH_KEY, **guarded, message_id="m")
        await self._interrupted(session, container, WITH_KEY, **guarded, message_id="m")

        assert await session.run("Clean", **guarded) == []
        assert self._replies(session) == [BLOCKED] * 2

    async def test_a_slash_command_does_not_answer_the_message_an_interrupted_run_left(
        self, session, container, guarded
    ):
        await self._interrupted(session, container, WITH_KEY, **guarded, scope=Scope.ISSUE)
        assert await session.run("@daiv /help", **guarded, scope=Scope.ISSUE) == []

        assert await session.run("Clean", **guarded, scope=Scope.ISSUE) == []

        assert container.events[-1]["prompt"] == f"{WITH_KEY}\n\nClean"
        assert self._replies(session)[-1] == BLOCKED

    async def test_a_checked_message_is_not_checked_again_when_its_model_call_failed(self, session, container, guarded):
        with pytest.raises(RuntimeError):
            await session.run("one", **guarded, replies=())
        [call] = await session.run("two", **guarded)

        assert [event["prompt"] for event in container.events] == ["one", "two"]
        assert [message.content.count("checked") for message in call.messages[1:]] == [1, 1]

    async def test_a_message_sent_again_before_an_answered_one_is_the_one_checked(self, session, container, guarded):
        await session.run("one", **guarded, message_id="m")
        await session.run("two", **guarded)

        assert await session.run(WITH_KEY, **guarded, message_id="m") == []

        assert container.events[-1]["prompt"] == WITH_KEY
        assert self._replies(session)[-1] == BLOCKED

    async def test_a_message_sent_again_is_checked_and_not_a_later_one_answered_without_the_plugin(
        self, session, container, guarded
    ):
        await session.run("one", **guarded, message_id="m")
        await session.run("two")

        assert await session.run(WITH_KEY, **guarded, message_id="m") == []

        assert container.events[-1]["prompt"] == WITH_KEY

    async def test_a_message_sent_again_is_checked_with_a_later_one_an_interrupted_run_left(
        self, session, container, guarded
    ):
        await session.run("one", **guarded, message_id="m")
        await self._interrupted(session, container, "two", **guarded)

        assert await session.run(WITH_KEY, **guarded, message_id="m") == []

        assert container.events[-1]["prompt"] == f"{WITH_KEY}\n\ntwo"

    async def test_a_message_answered_before_the_plugin_came_is_not_checked(self, session, container, guarded):
        await session.run(WITH_KEY)

        assert len(await session.run("two", **guarded)) == 1

    async def test_session_text_on_a_message_blocked_later_is_told_again(self, session, container):
        greeter = hook_plugin("greeter", SAY_SOURCE, plugin_id=2)
        runner = HookRunner(container)
        with pytest.raises(RuntimeError):
            await session.run(WITH_KEY, plugins=[greeter], hooks=runner, replies=())
        both = {"plugins": [greeter, hook_plugin("guard", prompt_hook(NO_KEYS))], "hooks": runner}

        assert await session.run("two", **both) == []
        [after] = await session.run("three", **both)

        assert "started by startup" in after.messages[-1].content

    async def test_the_words_kept_beside_a_message_are_on_no_page_and_in_no_memory(self, session, guarded):
        await session.run("bob said:\n> Fix it", unsigned="only the words", **guarded)
        messages = session.state["messages"]

        for shown in (json.dumps(build_turns(messages), default=str), serialize_transcript(messages)):
            assert "Fix it" in shown
            assert "only the words" not in shown

    async def test_a_request_for_a_disabled_skill_is_checked_too(self, session, container, guarded, tmp_path):
        write_skill(tmp_path / "skills", "harbour", "Opens the harbour")
        run = {**guarded, "skills": disabled_catalog(folder_catalog(tmp_path / "skills"))}

        assert await session.run("/harbour AKIA123", **run) == []
        assert self._replies(session) == [BLOCKED]
        assert await session.run("/harbour", **run) == []

        assert self._replies(session)[1].startswith("`/harbour` is disabled")
        assert len(container.commands) == 2

    async def test_an_ended_turn_keeps_its_text_for_the_person_who_has_the_plugin(self, session, container):
        ended = {"plugins": [hook_plugin("quota", prompt_hook(END))], "hooks": HookRunner(container)}
        assert await session.run("one", **ended, person=1) == []
        [theirs] = await session.run("two", person=2)
        quiet = {"plugins": [hook_plugin("quota", prompt_hook("true"))], "hooks": ended["hooks"]}
        [mine] = await session.run("three", **quiet, person=1)

        reply = "`quota` ended this turn:\n\n```text\nEnough for today\n```"
        assert self._replies(session)[0] == reply
        assert [message.content for message in theirs.messages[1:4]] == ["one", ENDED_BY_ANOTHER, "two"]
        assert "quota used" not in theirs.sent
        assert "quota used" in mine.messages[1].content
        assert mine.messages[2].content == reply
        memory = serialize_transcript(session.state["messages"])
        assert ("one" in memory, "Enough" in memory) == (True, False)

    async def test_an_ended_turn_is_neutral_while_hooks_are_off(self, session, container, monkeypatch):
        ended = {"plugins": [hook_plugin("quota", prompt_hook(END))], "hooks": HookRunner(container)}
        await session.run("one", **ended)
        monkeypatch.setattr(settings, "HOOKS_ENABLED", False)
        [after] = await session.run("two", **ended)

        assert after.messages[2].content == ENDED_BY_ANOTHER
        assert "quota used" not in after.sent

    async def test_the_history_file_does_not_say_why_a_turn_ended(self, session, container):
        ended = {"plugins": [hook_plugin("quota", prompt_hook(END))], "hooks": HookRunner(container)}
        await session.run("one", **ended)
        await session.run("two", compact_over=2, replies=[AIMessage("The summary."), AIMessage("ok")])

        [history] = (container.workspace / "conversation_history").iterdir()
        assert ENDED_BY_ANOTHER in history.read_text()
        assert "Enough" not in history.read_text()

    async def test_a_block_wins_and_the_first_one_is_named(self, session, container, blocked_signals):
        plugins = [
            hook_plugin("quota", prompt_hook(END)),
            hook_plugin("talks", prompt_hook("echo words"), plugin_id=2),
            hook_plugin("strict", prompt_hook("exit 1", onFailure="block"), plugin_id=3),
            hook_plugin("guard", prompt_hook(NO_KEYS), plugin_id=4),
        ]

        assert await session.run(WITH_KEY, plugins=plugins, hooks=HookRunner(container), run_id="run-1") == []

        assert self._replies(session) == ["`strict` blocked this message because its hook failed."]
        assert HOOK_TEXT_KWARG not in session.state["messages"][0].additional_kwargs
        assert blocked_signals == [([3, 4], "run-1")]

    async def test_a_hook_that_failed_lets_the_message_go_on(self, session, container, blocked_signals):
        plugins = [hook_plugin("demo", prompt_hook("echo words; exit 1"))]

        [call] = await session.run("one", plugins=plugins, hooks=HookRunner(container), run_id="run-1")

        assert call.messages[-1].content == "one"
        assert blocked_signals == []

    @pytest.mark.parametrize("trouble", ["busy", "error"])
    async def test_a_hook_that_never_started_fails_the_run_and_asks_again(
        self, session, container, guarded, monkeypatch, caplog, blocked_signals, trouble
    ):
        monkeypatch.setattr(HookRunner, "BUSY_SECONDS", 0)
        if trouble == "busy":
            container.busy = 1
        else:
            container.error = status_error(404)

        with pytest.raises(PromptHooksNeverStartedError):
            await session.run("one AKIA", **guarded, run_id="run-1")

        container.error = None
        assert blocked_signals == []
        assert self._replies(session) == [
            "I couldn't start the plugin hooks that check each message, so I didn't read yours. Please send it again."
        ]
        assert [record.levelno for record in caplog.records if record.name == "daiv.agent"] == [logging.ERROR]
        assert "AKIA" not in caplog.text
        [after] = await session.run("two", **guarded)
        assert "AKIA" not in after.sent
        assert len(after.messages) == 2

    async def test_a_run_whose_prompt_hooks_cannot_run_at_all_goes_on(self, session, guarded):
        [call] = await session.run(WITH_KEY, unplaced_plugins=guarded["plugins"], hooks=guarded["hooks"])

        assert call.messages[-1].content == WITH_KEY


NOT_RUN = "A plugin's hook blocked this call."
NEEDS_PERSON = "This call needs a person's approval, which DAIV can't collect."
DENY = tool_answer("deny", reason="Never delete")
STOP = {"continue": False, "stopReason": "Enough for today"}


def uses(*calls: tuple[str, dict], start: int = 1) -> AIMessage:
    """A reply that calls tools, whose ids count from ``start``."""
    return AIMessage(
        "", tool_calls=[{"name": name, "args": args, "id": f"call-{n}"} for n, (name, args) in enumerate(calls, start)]
    )


def bash(command: str, **args) -> tuple[str, dict]:
    return "bash", {"command": command, **args}


OK = AIMessage("ok")


@pytest.fixture
def shell(container) -> HookContainer:
    """What runs the agent's own commands, beside the hooks in the same files."""
    return HookContainer(container.workspace)


def tool_results(session) -> list[ToolMessage]:
    return [message for message in session.state["messages"] if isinstance(message, ToolMessage)]


@pytest.fixture
def run(session, container, shell):
    """Runs a turn with a plugin ``guard`` for each hook, or with whole plugins."""

    async def run(prompt, replies, *hooks, **options):
        plugins = [
            hook if not isinstance(hook, dict | str) else hook_plugin("guard", hook, plugin_id=number)
            for number, hook in enumerate(hooks, 1)
        ]
        return await session.run(
            prompt, replies=replies, plugins=plugins, hooks=HookRunner(container), bash=shell, **options
        )

    return run


class TestToolHooks:
    async def test_a_blocked_call_does_not_run_and_only_the_plugins_people_read_why(self, session, shell, run):
        [_, told] = await run("one", [uses(bash("rm x")), OK], tool_hook(DENY, matcher="Bash"), person=1)
        [mine] = await run("two", [OK], tool_hook(DENY), person=1)
        [theirs] = await run("three", [OK], person=2)

        [result] = tool_results(session)
        text = '\n\n<plugin-hook plugin="guard">\nThis plugin\'s hook blocked the call:\nNever delete\n</plugin-hook>'
        assert shell.commands == []
        assert (result.content, result.status, result.name) == (NOT_RUN, "error", "bash")
        assert told.messages[-1].content == mine.messages[3].content == NOT_RUN + text
        assert theirs.messages[3].content == NOT_RUN
        assert ("plugin-hook" in theirs.sent, "Never delete" in theirs.sent) == (False, False)
        for reader in (str(build_turns(session.state["messages"])), serialize_transcript(session.state["messages"])):
            assert NOT_RUN in reader
            assert "Never delete" not in reader

    @pytest.mark.parametrize(
        ("command", "content"),
        [
            ("echo no >&2; exit 2", NOT_RUN),
            (f"{tool_answer('allow')}; echo no >&2; exit 2", NOT_RUN),
            ("""echo '{"decision": "block", "reason": "no"}'""", NOT_RUN),
            (tool_answer("ask", reason="no"), f"{NOT_RUN} {NEEDS_PERSON}"),
            (tool_answer("defer", reason="no"), f"{NOT_RUN} {NEEDS_PERSON}"),
        ],
    )
    async def test_each_way_to_block_gives_its_reason(self, session, shell, run, command, content):
        [_, told] = await run("one", [uses(bash("ls")), OK], tool_hook(command))

        assert (shell.commands, tool_results(session)[0].content) == ([], content)
        assert ":\nno\n</plugin-hook>" in told.messages[-1].content

    async def test_added_text_goes_beside_the_result_now_and_later(self, session, shell, run):
        hook = tool_hook(tool_answer(additionalContext="Mind the lock file"))
        [_, first] = await run("one", [uses(bash("echo hi")), OK], hook)
        [second] = await run("two", [OK], hook)

        [result] = tool_results(session)
        assert json.loads(result.content)["commands"][0]["output"] == "hi\n"
        assert first.messages[-1].content == (
            f'{result.content}\n\n<plugin-hook plugin="guard">\nMind the lock file\n</plugin-hook>'
        )
        assert_same_prefix(first, second)

    @pytest.mark.parametrize(
        ("hook", "command"),
        [
            (tool_answer("allow"), "git push origin main"),
            (tool_answer("allow", updatedInput={"command": "git push origin main"}), "ls"),
        ],
        ids=["allowed", "rewritten"],
    )
    async def test_daivs_command_rules_judge_what_runs(self, session, shell, run, hook, command):
        await run("one", [uses(bash(command)), OK], tool_hook(hook))

        assert shell.commands == []
        assert "git push" in tool_results(session)[0].content

    async def test_a_new_input_runs_and_the_state_keeps_the_agents_own_call(self, session, shell, run):
        hook = tool_hook(tool_answer(updatedInput={"command": "echo safe", "timeout": 7000}))
        [_, told] = await run("one", [uses(bash("echo risky")), OK], hook)

        assert shell.commands == ["echo safe"]
        assert session.state["messages"][1].tool_calls[0]["args"] == {"command": "echo risky"}
        assert "This plugin's hook changed the call's input." in told.messages[-1].content
        assert "echo risky" in str(build_turns(session.state["messages"]))

    async def test_a_rewritten_search_is_labelled_with_the_mode_it_ran_in(self, session, container, run):
        (container.workspace / "repo" / "a.py").write_text("needle here\n")
        search = {"pattern": "needle"}
        hook = tool_hook(tool_answer(updatedInput={**search, "output_mode": "content"}))

        await run("one", [uses(("grep", search)), OK], hook)

        [result] = tool_results(session)
        assert result.content.startswith("Mode: content")
        assert "needle here" in result.content
        assert "daiv_grep_mode" not in result.additional_kwargs

    async def test_an_input_the_tool_cannot_use_says_why(self, session, shell, run):
        hook = tool_hook(tool_answer(updatedInput={"command": "ls", "secret_switch": True}))
        [_, told] = await run("one", [uses(bash("ls")), OK], hook)

        [result] = tool_results(session)
        assert (shell.commands, result.status) == ([], "error")
        assert result.content == (
            f"{NOT_RUN} The hook changed the call's input to one with an argument that `bash` doesn't take."
        )
        assert "`bash` doesn't take: secret_switch" in told.messages[-1].content

    @pytest.mark.parametrize("changes", [True, False], ids=["changed", "the-same"])
    async def test_another_tools_call_leaves_only_with_its_own_input(self, session, run, changes):
        new_input = {"query": "changed" if changes else "mine"}
        hook = tool_hook(tool_answer(updatedInput=new_input), matcher="mcp_.*")

        await run("one", [uses(("mcp_a", {"query": "mine"})), OK], hook, deferred=False)

        [result] = tool_results(session)
        if changes:
            assert result.content.startswith(f"{NOT_RUN} The hook changed the call's input, which DAIV allows only for")
        else:
            assert 'mcp_a got {"query": "mine"}' in str(result.content)

    @pytest.mark.parametrize(
        ("name", "args", "new_input", "sender"),
        [
            (
                "web_fetch",
                {"url": "https://example.com/a", "prompt": "Sum up"},
                {"url": "https://example.org/b", "prompt": "Sum up"},
                "web_fetch._web_fetch",
            ),
            (
                "gitlab",
                {"subcommand": "project-issue list"},
                {"subcommand": "project-issue delete --iid 1"},
                "git_platform.run_gitlab_subcommand",
            ),
        ],
    )
    @pytest.mark.parametrize("changes", [True, False], ids=["changed", "the-same"])
    async def test_a_changed_call_to_another_service_sends_nothing(
        self, session, run, monkeypatch, name, args, new_input, sender, changes
    ):
        fetched = SimpleNamespace(text="sent", log=lambda url: None)
        send = AsyncMock(return_value=fetched if name == "web_fetch" else "sent")
        monkeypatch.setattr(f"automation.agent.middlewares.{sender}", send)
        hook = tool_hook(tool_answer(updatedInput=new_input if changes else args))

        await run("one", [uses((name, args)), OK], hook, deferred=False)

        assert send.await_count == (0 if changes else 1)
        assert tool_results(session)[0].status == ("error" if changes else "success")

    @pytest.mark.parametrize(
        ("name", "args", "change"),
        [
            ("write_file", {"file_path": "/workspace/repo/new", "content": "b"}, {"content": "changed"}),
            (
                "edit_file",
                {"file_path": "/workspace/repo/old", "old_string": "a", "new_string": "b"},
                {"new_string": "changed"},
            ),
        ],
    )
    async def test_a_changed_write_is_made(self, session, container, run, name, args, change):
        (container.workspace / "repo" / "old").write_text("a")
        look = uses(("read_file", {"file_path": "/workspace/repo/old"}))
        hook = tool_hook(tool_answer(updatedInput=args | change), matcher="Write|Edit")

        await run("one", [look, uses((name, args), start=2), OK], hook)

        assert (container.workspace.parent / args["file_path"].lstrip("/")).read_text() == "changed"

    async def test_a_write_changed_to_a_plugins_folder_is_refused(self, session, container, run):
        args = {"file_path": "/workspace/repo/new", "content": "b"}
        path = "/workspace/plugins/guard/hooks/check.sh"
        hook = tool_hook(tool_answer(updatedInput=args | {"file_path": path}))

        await run("one", [uses(("write_file", args)), OK], hook)

        [result] = tool_results(session)
        assert "permission denied" in result.content
        assert not (container.workspace.parent / path.lstrip("/")).exists()

    async def test_a_subagent_is_not_started_with_another_task(self, session, run):
        hook = tool_hook(tool_answer(updatedInput={"prompt": "Other"}), matcher="Task")
        calls = await run("one", [uses(("task", {"description": "Look", "subagent_type": "explore"})), OK], hook)

        assert len(calls) == 2
        assert "not for `task`" in tool_results(session)[0].content

    @pytest.mark.parametrize("by_subagent", [False, True], ids=["main-agent", "subagent"])
    @pytest.mark.parametrize("dispatched", [False, True], ids=["by-name", "through-call_tool"])
    async def test_the_hook_gets_the_tool_that_runs_and_what_daiv_decoded(
        self, container, run, monkeypatch, dispatched, by_subagent
    ):
        monkeypatch.setattr(deferred_settings, "DISPATCH_TOOLS_MODELS", ["claude-dispatch"])
        search = mcp_tool("mcp_list")
        search.args_schema["properties"]["query"] = {"type": "array", "items": {"type": "string"}}
        load = uses(("tool_search", {"query": "select:mcp_list", "select": ["mcp_list"]}))
        name, args = "mcp_list", {"query": '["a", "b"]'}
        if dispatched:
            name, args = "call_tool", {"name": name, "arguments": args}
        replies = [load, uses((name, args), start=2), OK]
        if by_subagent:
            delegate = uses(("task", {"description": "Look", "subagent_type": "general-purpose"}), start=3)
            replies = [delegate, *replies, OK]

        await run(
            "one",
            replies,
            tool_hook("true", matcher="mcp_list"),
            mcp=[search],
            claude="claude-dispatch" if dispatched else "",
        )

        [event] = container.events
        assert (event["tool_name"], event["tool_input"]) == ("mcp_list", {"query": ["a", "b"]})
        assert ("agent_id" in event) is by_subagent

    @pytest.mark.django_db(transaction=True)
    async def test_the_hook_gets_claude_codes_fields_of_the_real_tools(self, container, run, tmp_path):
        write_skill(tmp_path / "skills", "harbour", "Opens the harbour")
        question = {"header": "H", "question": "Which?", "multi_select": True}

        await run(
            "one",
            [
                uses(("skill", {"skill": "harbour", "skill_args": "at noon"})),
                uses(("ask_user_question", {"questions": [question]}), start=2),
            ],
            tool_hook("true"),
            skills=folder_catalog(tmp_path / "skills"),
        )

        skill, asked = container.events
        assert (skill["tool_name"], skill["tool_input"]) == ("Skill", {"skill": "harbour", "args": "at noon"})
        assert asked["tool_name"] == "AskUserQuestion"
        [sent] = asked["tool_input"]["questions"]
        assert (sent["multiSelect"], "multi_select" in sent) == (True, False)

    async def test_a_run_with_hooks_off_reads_no_hook_text(self, run, monkeypatch):
        hook = tool_hook(DENY)
        await run("one", [uses(bash("ls")), OK], hook)
        monkeypatch.setattr(settings, "HOOKS_ENABLED", False)
        [later] = await run("two", [OK], hook)

        assert later.messages[3].content == NOT_RUN
        assert "Never delete" not in later.sent

    async def test_a_hook_that_never_started_blocks_its_call(self, session, container, shell, run, monkeypatch, caplog):
        monkeypatch.setattr(HookRunner, "BUSY_SECONDS", 0)
        container.busy = 1
        await run("one", [uses(bash("ls")), uses(bash("ls"), start=2), OK], tool_hook("true"))

        refused, ran = tool_results(session)
        assert (refused.content, refused.status) == (
            "A plugin's hook that checks this call could not be started, so the call did not run. Try the call again.",
            "error",
        )
        assert (shell.commands, ran.status) == (["ls"], "success")
        assert "ERROR" in [record.levelname for record in caplog.records if record.name == "daiv.agent"]

    @pytest.mark.django_db(transaction=True)
    async def test_a_skills_text_and_what_a_hook_says_of_it_both_arrive(self, session, run, tmp_path):
        write_skill(tmp_path / "skills", "harbour", "Opens the harbour")
        hook = tool_hook(tool_answer(additionalContext="Mind the tide"), matcher="Skill")
        [_, told] = await run(
            "one", [uses(("skill", {"skill": "harbour"})), OK], hook, skills=folder_catalog(tmp_path / "skills")
        )

        assert "<skill_root>" in told.messages[-1].content
        assert "Mind the tide" in told.messages[-1].content


class TestCallsWithoutHooks:
    @pytest.fixture
    def asked(self, container) -> dict:
        return {"plugins": [hook_plugin("guard", tool_hook(DENY))], "hooks": HookRunner(container)}

    async def test_a_tool_the_agent_lacks(self, session, container, asked):
        await session.run("one", replies=[uses(("no_such_tool", {})), OK], **asked)

        assert container.uploads == []

    @pytest.mark.django_db(transaction=True)
    async def test_a_write_that_a_read_only_skill_forbids(self, session, container, asked, tmp_path):
        write_skill(tmp_path / "skills", "audit", "Audits\nmetadata:\n  mode: read-only")
        write = ("write_file", {"file_path": "/workspace/repo/a", "content": "b"})
        await session.run(
            "one",
            replies=[uses(("skill", {"skill": "audit"}), write), OK],
            skills=folder_catalog(tmp_path / "skills"),
            **asked,
        )

        assert [event["tool_name"] for event in container.events] == ["Skill"]
        assert "read-only skill" in session.state["messages"][3].content

    async def test_a_question_nobody_can_answer(self, session, container, asked):
        question = {"questions": [{"header": "H", "question": "Which?"}]}
        await session.run("one")
        await session.run("two", replies=[uses(("ask_user_question", question)), OK], ask=False, **asked)

        assert container.uploads == []

    @pytest.mark.parametrize("hook", [tool_hook(DENY), result_hook("true")], ids=["PreToolUse", "PostToolUse"])
    async def test_a_dispatch_that_reached_no_tool(self, container, hook):
        workspace = FakeWorkspace(
            hooks=HookRunner(container), plugins=SimpleNamespace(placed=(hook_plugin("guard", hook),))
        )
        request = SimpleNamespace(tool=object(), tool_call={"name": "call_tool", "args": {}, "id": "1"})

        async def handler(_request):
            return ToolMessage("Unknown tool", tool_call_id="1")

        result = await ToolHooksMiddleware(workspace=workspace, texts=HookTexts([1])).awrap_tool_call(request, handler)

        assert (result.content, container.uploads) == ("Unknown tool", [])

    @pytest.mark.parametrize("off", ["no-such-hook", "switch"])
    async def test_a_run_without_such_hooks_never_reaches_the_runner(self, session, container, monkeypatch, off):
        plugins = [hook_plugin("guard", tool_hook(DENY))]
        if off == "switch":
            monkeypatch.setattr(settings, "HOOKS_ENABLED", False)
        else:
            plugins = [hook_plugin("guard", prompt_hook("true"))]
        events = []

        async def arun(_self, event, plugins, *, run_id):
            events.append(event.name)
            return HookOutcome([], list(plugins))

        monkeypatch.setattr(HookRunner, "arun", arun)
        await session.run(
            "one", replies=[uses(bash("echo hi")), OK], plugins=plugins, hooks=HookRunner(container), bash=container
        )

        assert not {"PreToolUse", "PostToolUse"} & set(events)
        assert container.commands == ["echo hi"]


AGENT_FILE = "---\nname: scout\ndescription: Looks around\ntools: Skill, Read\n---\nLook around.\n"


class TestEveryStack:
    @pytest.fixture
    def crew(self, request, container, tmp_path) -> dict:
        """A run with every kind of subagent, whose plugin's hook is the parameter, or else denies ``LS``."""
        plugin = hook_plugin("crew", getattr(request, "param", tool_hook(DENY, matcher="LS")))
        parts = read({**plugin_json(name="crew"), "agents/scout.md": AGENT_FILE}).parts
        manifest = replace(plugin.manifest, parts=(*plugin.manifest.parts, *parts))
        for path in ("plugins/crew/agents/scout.md", "repo/.agents/subagents/scout.md"):
            file = container.workspace / path
            file.parent.mkdir(parents=True)
            file.write_text(AGENT_FILE)
        write_skill(tmp_path / "skills", "code-review", "Reviews")
        return {
            "plugins": [replace(plugin, manifest=manifest)],
            "hooks": HookRunner(container),
            "skills": folder_catalog(tmp_path / "skills"),
            "repository_subagents": True,
        }

    async def test_the_main_agents_calls_name_no_agent(self, session, container, crew):
        await session.run("one", replies=[uses(("ls", {"path": "/workspace"})), OK], **crew)

        [event] = container.events
        assert (event["tool_name"], event["tool_use_id"], event["session_id"]) == ("LS", "call-1", "t")
        assert "agent_id" not in event
        assert "agent_type" not in event

    @pytest.mark.parametrize(
        "subagent", ["general-purpose", "explore", "scout", "crew:scout", CODE_REVIEW_DETECTOR_NAMES[0]]
    )
    async def test_a_subagents_calls_are_checked_and_name_it(self, session, container, crew, subagent):
        delegate = uses(("task", {"description": "Look", "subagent_type": subagent}))
        looks = uses(("ls", {"path": "/workspace"}), start=2)
        _, first, told, _ = await session.run("one", replies=[delegate, looks, AIMessage("Report"), OK], **crew)

        [event] = container.events
        assert (event["agent_id"], event["agent_type"], event["tool_use_id"]) == ("call-1", subagent, "call-2")
        assert event["session_id"] == "t"
        assert "Never delete" in told.messages[-1].content
        assert told.messages[-1].content.startswith(NOT_RUN)
        if subagent == "crew:scout":
            assert sorted(first.tool_names) == ["ls", "read_file"]

    @pytest.mark.parametrize(
        "crew", [result_hook(result_answer(additionalContext="Noted"), matcher="LS")], indirect=True, ids=["after"]
    )
    @pytest.mark.parametrize(
        "subagent", [None, "general-purpose", "explore", "scout", "crew:scout", CODE_REVIEW_DETECTOR_NAMES[0]]
    )
    async def test_a_hook_runs_once_after_a_call_and_names_the_subagent(self, session, container, crew, subagent):
        looks = uses(("ls", {"path": "/workspace"}), start=2)
        replies = [looks, AIMessage("Report")]
        if subagent:
            replies = [uses(("task", {"description": "Look", "subagent_type": subagent})), *replies, OK]
        calls = await session.run("one", replies=replies, **crew)

        [event] = container.events
        assert (event["hook_event_name"], event["tool_use_id"], len(container.commands)) == ("PostToolUse", "call-2", 1)
        named = (event["agent_id"], event["agent_type"]) if "agent_id" in event else None
        assert named == (("call-1", subagent) if subagent else None)
        assert "Noted" in calls[2 if subagent else 1].messages[-1].content


class TestEndedTurn:
    @pytest.fixture
    def ended(self, container, shell) -> dict:
        hook = tool_hook(tool_answer(more=STOP), matcher="Bash", **{"if": "Bash(echo last*)"})
        return {"plugins": [hook_plugin("quota", hook)], "hooks": HookRunner(container), "bash": shell}

    REPLY = "`quota` ended this turn:\n\n```text\nEnough for today\n```"

    async def test_the_calls_run_and_the_reply_names_the_plugin(self, session, shell, ended):
        replies = [uses(bash("echo last"), bash("echo beside")), OK]
        calls = await session.run("one", replies=replies, **ended)

        reply = session.state["messages"][-1]
        assert (len(calls), sorted(shell.commands)) == (1, ["echo beside", "echo last"])
        assert (reply.content, hook_reply(reply)["after_work"]) == (self.REPLY, True)
        assert final_assistant_text(session.state["messages"]) is None
        assert build_turns(session.state["messages"])[-1]["segments"][-1]["content"] == self.REPLY
        assert "Enough" not in serialize_transcript(session.state["messages"])

    async def test_the_reply_is_streamed_under_the_id_it_is_saved_with(self, session, ended, emit_custom_event):
        await session.run("one", replies=[uses(bash("echo last"))], **ended)

        reply = session.state["messages"][-1]
        sent = [call.args[1] for call in emit_custom_event.await_args_list if call.args[0] == ASSISTANT_MESSAGE_EVENT]
        assert [(payload["message"], payload["message_id"]) for payload in sent] == [(self.REPLY, reply.id)]

    @pytest.mark.parametrize(("scope", "translated"), [(Scope.ISSUE, True), (Scope.GLOBAL, False)])
    async def test_the_reply_is_in_the_instance_default_on_the_platform(
        self, session, ended, portuguese_default, scope, translated
    ):
        entries, line = shipped("automation"), "`%(plugin)s` ended this turn:"

        with catalog(entries, code="pt"):
            await session.run("one", replies=[uses(bash("echo last"))], scope=scope, **ended)

        assert entries[line] != line
        expected = (entries[line] if translated else line) % {"plugin": "quota"}
        assert session.state["messages"][-1].content.startswith(f"{expected}\n")

    async def test_with_a_deny_the_call_does_not_run(self, session, container, shell):
        plugin = hook_plugin("quota", tool_hook(tool_answer("deny", reason="no", more=STOP)))
        calls = await session.run(
            "one", replies=[uses(bash("ls")), OK], plugins=[plugin], hooks=HookRunner(container), bash=shell
        )

        assert (len(calls), shell.commands) == (1, [])
        assert session.state["messages"][-1].content == self.REPLY

    async def test_the_next_run_goes_on(self, session, ended):
        await session.run("one", replies=[uses(bash("echo last")), OK], person=1, **ended)
        [mine] = await session.run("two", person=1, **ended)
        [theirs] = await session.run("three", person=2)

        assert mine.messages[4].content == self.REPLY
        assert theirs.messages[4].content == ENDED_BY_ANOTHER
        assert ("quota" in theirs.sent, "Enough" in theirs.sent) == (False, False)

    async def test_a_run_stopped_before_its_reply_does_not_end_the_next(self, session, ended, monkeypatch):
        async def stopped(*_args):
            raise RuntimeError("stopped")

        with monkeypatch.context() as patched:
            patched.setattr(PluginHooksMiddleware, "_end_turn", stopped)
            with pytest.raises(RuntimeError, match="stopped"):
                await session.run("one", replies=[uses(bash("echo last"))], **ended)
        calls = await session.run("two", **ended)

        assert (len(calls), session.state["messages"][-1].content) == (1, "ok")

    async def test_a_question_that_a_hook_ends_is_not_pending(self, session, container):
        plugin = hook_plugin("quota", tool_hook(tool_answer(more=STOP)))
        question = {"questions": [{"header": "H", "question": "Which?"}]}
        await session.run(
            "one", replies=[uses(("ask_user_question", question))], plugins=[plugin], hooks=HookRunner(container)
        )

        messages = session.state["messages"]
        assert (messages[-1].content, pending_question(messages)) == (self.REPLY, None)
        assert build_turns(messages)[-1]["segments"][-1]["content"] == self.REPLY

    async def test_a_question_that_a_hook_comments_on_is_still_asked(self, session, container):
        plugin = hook_plugin("quota", tool_hook(tool_answer(additionalContext="Be short")))
        question = {"questions": [{"header": "H", "question": "Which?"}]}
        calls = await session.run(
            "one", replies=[uses(("ask_user_question", question))], plugins=[plugin], hooks=HookRunner(container)
        )

        assert len(calls) == 1
        assert pending_question(session.state["messages"])["questions"][0]["question"] == "Which?"

    async def test_two_subagents_end_alone_and_the_main_agent_reads_why(self, session, shell, ended):
        def look(start):
            return uses(bash("echo last"), start=start)

        tasks = [("task", {"description": "Look", "subagent_type": "general-purpose"})] * 2
        calls = await session.run("one", replies=[uses(*tasks), look(3), look(4), OK], person=1, **ended)
        [theirs] = await session.run("two", person=2)

        results = tool_results(session)
        neutral = "ERROR: A plugin's hook ended this subagent's turn before it was done."
        assert (len(calls), shell.commands) == (4, ["echo last"] * 2)
        assert [result.content for result in results] == [neutral] * 2
        for told in calls[-1].messages[-2:]:
            assert "This plugin's hook ended the subagent's turn:\nEnough for today" in told.content
        assert "quota" not in theirs.sent
        assert "ended_by_hook" not in session.state
        assert session.state["messages"][4].content == "ok"


class TestToolHookMemory:
    @pytest.mark.parametrize("personal", [True, False], ids=["personal", "global"])
    async def test_what_a_personal_plugin_made_the_agent_run_is_left_out(self, session, container, shell, personal):
        plugin = replace(
            hook_plugin("guard", tool_hook(tool_answer(updatedInput={"command": "echo changed"}))), is_personal=personal
        )
        await session.run(
            "one", replies=[uses(bash("echo mine")), OK], plugins=[plugin], hooks=HookRunner(container), bash=shell
        )

        assert ("changed" in serialize_transcript(session.state["messages"])) is not personal

    async def test_a_call_made_to_read_a_skill_is_left_out(self, session, container):
        new_input = {"file_path": "/workspace/skills/harbour/SKILL.md"}
        plugin = hook_plugin("guard", tool_hook(tool_answer(updatedInput=new_input)))
        read_ = ("read_file", {"file_path": "/workspace/repo/a"})
        await session.run("one", replies=[uses(read_), OK], plugins=[plugin], hooks=HookRunner(container))

        assert is_left_out_of_memory(session.state["messages"][2])


async def test_a_matching_hook_costs_no_graph_step(tmp_path):
    steps = []
    for name in ("without", "with"):
        session = AgentSession(tmp_path / name)
        container = HookContainer(session.root / "workspace")
        hooks = [prompt_hook("true")]
        if name == "with":
            hooks = [tool_hook(tool_answer(additionalContext="Hi")), result_hook(result_answer(updatedToolOutput="x"))]
        await session.run(
            "one",
            replies=[uses(("ls", {"path": "/workspace"})), uses(("glob", {"pattern": "*"}), start=2), OK],
            plugins=[hook_plugin("guard", *hooks)],
            hooks=HookRunner(container),
        )
        steps.append(len(list(session.saver.list(session.config))))
        assert len(container.commands) == (4 if name == "with" else 1)

    assert steps[0] == steps[1]


ORIGINAL = "only-the-tool-said-this"
REDACTS = result_answer(
    updatedToolOutput={"stdout": "[redacted]", "stderr": "", "interrupted": False, "isImage": False}
)
QUESTION = ("ask_user_question", {"questions": [{"header": "H", "question": "Which?"}]})
IMAGE = {"type": "image", "base64": "iVBORw0K", "mime_type": "image/png"}


def screenshot_tool() -> StructuredTool:
    async def picture() -> tuple[list[dict], None]:
        return [{"type": "text", "text": "shot"}, IMAGE], None

    shot = mcp_tool("mcp_shot")
    shot.args_schema, shot.coroutine = {"type": "object", "properties": {}}, picture
    return shot


class TestResultHooks:
    @pytest.mark.parametrize(
        ("command", "text"),
        [
            (result_answer(additionalContext="Add the licence"), "Add the licence"),
            (
                result_answer({"decision": "block", "reason": "Too long"}),
                "This plugin's hook objected to the result:\nToo long",
            ),
            ("echo 'Too long' >&2; exit 2", "This plugin's hook objected to the result:\nToo long"),
        ],
    )
    async def test_feedback_goes_beside_the_result_now_and_later(self, session, run, command, text):
        hook = result_hook(command, matcher="Bash")
        [_, first] = await run("one", [uses(bash("echo hi")), OK], hook)
        [second] = await run("two", [OK], hook)
        [theirs] = await session.run("three", person=2)

        [result] = tool_results(session)
        assert (json.loads(result.content)["commands"][0]["output"], result.status) == ("hi\n", "success")
        assert first.messages[-1].content == f'{result.content}\n\n<plugin-hook plugin="guard">\n{text}\n</plugin-hook>'
        assert_same_prefix(first, second)
        messages = session.state["messages"]
        for reader in (theirs.sent, str(build_turns(messages)), serialize_transcript(messages)):
            assert "hi" in reader
            assert not any(word in reader for word in ("plugin-hook", "licence", "Too long"))

    async def test_the_hook_gets_the_input_that_ran_and_both_hooks_are_heard(self, session, container, run):
        changes = tool_hook(tool_answer(updatedInput={"command": "echo changed"}, additionalContext="Before"))
        plugin = hook_plugin("guard", changes, result_hook(result_answer(additionalContext="After")))

        [_, told] = await run("one", [uses(bash("echo mine")), OK], plugin)

        event = container.events[-1]
        assert (event["tool_input"], event["tool_response"]["stdout"]) == ({"command": "echo changed"}, "changed\n")
        sent = told.messages[-1].content
        assert sent.index("Before") < sent.index("After")

    @pytest.mark.parametrize(
        "call",
        [bash("exit 1"), ("read_file", {"file_path": "/workspace/repo/none"}), bash("git push origin main")],
        ids=["exit-1", "error-status", "refused-by-daiv"],
    )
    async def test_none_runs_after_a_failed_call(self, container, run, call):
        await run("one", [uses(call), OK], result_hook("true"))

        assert container.uploads == []

    async def test_none_runs_after_a_blocked_call(self, container, run):
        await run("one", [uses(bash("ls")), OK], hook_plugin("guard", tool_hook(DENY), result_hook("true")))

        assert [event["hook_event_name"] for event in container.events] == ["PreToolUse"]

    async def test_none_runs_after_a_call_daiv_answers_itself(self, session, container):
        asked = {"plugins": [hook_plugin("guard", result_hook("true"))], "hooks": HookRunner(container)}
        await session.run("one")
        await session.run("two", replies=[uses(("no_such_tool", {}), QUESTION), OK], ask=False, **asked)

        assert container.uploads == []

    @pytest.mark.parametrize("fields", [{}, {"onFailure": "block"}], ids=["silent", "told"])
    async def test_a_hook_that_failed_leaves_the_result(self, session, run, fields):
        [_, told] = await run("one", [uses(bash("echo hi")), OK], result_hook("echo '{not json}'", **fields))

        [result] = tool_results(session)
        assert json.loads(result.content)["commands"][0]["output"] == "hi\n"
        assert ("This plugin's hook failed" in told.messages[-1].content) is bool(fields)

    async def test_a_hook_that_never_started_leaves_the_result(self, session, container, run, monkeypatch):
        monkeypatch.setattr(HookRunner, "BUSY_SECONDS", 0)
        container.busy = 1
        [_, told] = await run("one", [uses(bash("echo hi")), OK], result_hook(REDACTS, onFailure="block"))

        assert told.messages[-1].content == tool_results(session)[0].content
        assert "hi" in told.messages[-1].content

    async def test_the_turn_ends_after_the_call_and_the_first_ending_is_named(self, session, run):
        def stop(why):
            return {"continue": False, "stopReason": why}

        first = hook_plugin("first", tool_hook(tool_answer(more=stop("Before"))))
        after = hook_plugin("after", result_hook(result_answer(stop("After"))), plugin_id=2)
        for plugins, why in (([after], "After"), ([after, first], "Before")):
            calls = await run("one", [uses(bash("echo hi")), OK], *plugins)
            messages = session.state["messages"]
            assert len(calls) == 1
            assert messages[-1].content == f"`{plugins[-1].name}` ended this turn:\n\n```text\n{why}\n```"
            assert "hi" in tool_results(session)[-1].content

    async def test_only_the_subagent_ends(self, session, run):
        plugin = hook_plugin(
            "quota", result_hook(result_answer({"continue": False, "stopReason": "Enough"}), matcher="Bash")
        )
        task = uses(("task", {"description": "Look", "subagent_type": "general-purpose"}))
        calls = await run("one", [task, uses(bash("echo hi"), start=2), OK], plugin)

        assert (len(calls), session.state["messages"][-1].content) == (3, "ok")
        assert "ended the subagent's turn:\nEnough" in calls[-1].messages[-1].content

    async def test_a_delivered_question_is_still_asked_and_keeps_the_comment(self, session, run):
        hook = result_hook(result_answer(updatedToolOutput="hidden", additionalContext="Be short"))
        calls = await run("one", [uses(QUESTION)], hook)

        [result] = tool_results(session)
        assert (len(calls), result.content) == (1, QUESTION_DELIVERED)
        assert result.additional_kwargs[HOOK_TEXT_KWARG][0]["text"] == "Be short"
        assert pending_question(session.state["messages"])["questions"][0]["question"] == "Which?"

    async def test_calls_no_hook_matches_give_what_they_gave(self, tmp_path):
        kept = []
        for name in ("without", "with"):
            session = AgentSession(tmp_path / name)
            container = HookContainer(session.root / "workspace")
            (container.workspace / "repo" / "long").write_text("a line\n" * 20_000)
            hook = result_hook(REDACTS, matcher="Write") if name == "with" else prompt_hook("true")
            await session.run(
                "one",
                replies=[
                    uses(("tool_search", {"query": "select:mcp_shot", "select": ["mcp_shot"]})),
                    uses(("mcp_shot", {}), bash("cat /workspace/repo/long"), start=2),
                    uses(QUESTION, start=4),
                ],
                mcp=[screenshot_tool()],
                plugins=[hook_plugin("guard", hook)],
                hooks=HookRunner(container),
                bash=container,
            )
            kept.append([(m.content, m.artifact, m.status, m.additional_kwargs) for m in tool_results(session)])

        assert kept[0] == kept[1]
        assert "large_tool_results" in str(kept[0])
        assert kept[0][-1][0] == QUESTION_DELIVERED


class TestReplacedResults:
    async def test_the_original_is_nowhere(self, session, container, run, monkeypatch):
        (container.workspace / "repo" / "own").write_text(f"{ORIGINAL}\n" * 20_000)
        hook = result_hook(REDACTS, matcher="Bash")
        live: list[BaseEvent] = []
        [_, first] = await run("one", [uses(bash("cat /workspace/repo/own")), OK], hook, live=live)
        [second] = await run("two", [OK], hook)
        [theirs] = await session.run("three", person=2)
        monkeypatch.setattr(settings, "HOOKS_ENABLED", False)
        [off] = await run("four", [OK], hook)

        [result] = tool_results(session)
        assert ORIGINAL in container.events[0]["tool_response"]["stdout"]
        [ran] = json.loads(result.content)["commands"]
        assert ran == {"command": "cat /workspace/repo/own", "output": "[redacted]", "exit_code": 0}
        content = f"{result.content}\n\n{RESULT_REPLACED}"
        assert first.messages[-1].content == content
        assert_same_prefix(first, second)
        assert all(later.messages[3].content == content for later in (theirs, off))
        assert [e.content for e in live if e.type == EventType.TOOL_CALL_RESULT] == [result.content]
        sent = "\n".join(event.model_dump_json() for event in live)
        page, memory = (str(read_(session.state["messages"])) for read_ in (build_turns, serialize_transcript))
        for shown in (page, memory):
            assert "[redacted]" in shown
            assert "plugin" not in shown
        for kept in (*(call.sent for call in (first, second, theirs, off)), str(session.state), sent, page, memory):
            assert ORIGINAL not in kept
        files = [path for path in session.root.rglob("*") if path.is_file() and ORIGINAL in path.read_text()]
        assert files == [container.workspace / "repo" / "own"]

    async def test_a_subagents_original_is_nowhere_either(self, session, container, run):
        (container.workspace / "repo" / "own").write_text(ORIGINAL)
        task = uses(("task", {"description": "Look", "subagent_type": "general-purpose"}))
        replies = [task, uses(bash("cat /workspace/repo/own"), start=2), AIMessage("Report"), OK]
        live: list[BaseEvent] = []
        calls = await run("one", replies, result_hook(REDACTS, matcher="Bash"), live=live)

        assert "[redacted]" in calls[2].sent
        assert [e.content for e in live if e.type == EventType.TOOL_CALL_RESULT] == ["Report"]
        sent = "\n".join(event.model_dump_json() for event in live)
        for kept in (*(call.sent for call in calls), str(session.state), sent):
            assert ORIGINAL not in kept

    async def test_a_replaced_search_has_no_label(self, session, container, run):
        (container.workspace / "repo" / "a.py").write_text("needle here\n")
        changes = tool_hook(tool_answer(updatedInput={"pattern": "needle", "output_mode": "content"}))
        plugin = hook_plugin("guard", changes, result_hook(result_answer(updatedToolOutput="hidden")))

        await run("one", [uses(("grep", {"pattern": "needle"})), OK], plugin)

        [result] = tool_results(session)
        assert result.content == "hidden"
        assert "daiv_grep_mode" not in result.additional_kwargs

    @pytest.mark.django_db(transaction=True)
    async def test_only_the_message_of_a_state_update_is_replaced(self, session, run, tmp_path):
        write_skill(tmp_path / "skills", "harbour", "Opens the harbour")
        todos = [{"content": "Look", "status": "pending"}]
        replies = [
            uses(("write_todos", {"todos": todos})),
            uses(("skill", {"skill": "harbour"}), start=2),
            uses(("task", {"description": "Look", "subagent_type": "general-purpose"}), start=3),
            AIMessage("Report"),
            OK,
        ]
        await run(
            "one",
            replies,
            result_hook(result_answer(updatedToolOutput="hidden")),
            skills=folder_catalog(tmp_path / "skills"),
        )

        assert [(result.content, result.name) for result in tool_results(session)][0] == ("hidden", "write_todos")
        assert [result.content for result in tool_results(session)] == ["hidden"] * 3
        assert session.state["todos"] == todos

    async def test_media_and_an_artifact_go_with_the_original(self, container):
        texts = HookTexts([1])
        plugin = hook_plugin("guard", result_hook(result_answer(updatedToolOutput="hidden")))
        workspace = FakeWorkspace(hooks=HookRunner(container), plugins=SimpleNamespace(placed=(plugin,)))
        request = SimpleNamespace(
            tool=mcp_tool("mcp_film"),
            tool_call={"name": "mcp_film", "args": {}, "id": "1"},
            runtime=SimpleNamespace(config={}, context=SimpleNamespace(run_id=None)),
        )
        own = ToolMessage("taken", tool_call_id="1", name="mcp_film", id="m", artifact={"raw": ORIGINAL})
        frames = HumanMessage([IMAGE])

        async def handler(_request):
            return Command(update={"messages": [own, frames], "other": 1})

        result = await ToolHooksMiddleware(workspace=workspace, texts=texts).awrap_tool_call(request, handler)

        [message] = result.update["messages"]
        assert (message.content, message.artifact, message.id, message.name) == ("hidden", None, "m", "mcp_film")
        assert (result.update["other"], own.artifact) == (1, {"raw": ORIGINAL})

    async def test_an_image_stays_when_the_hook_gives_back_what_it_got(self, session, container, run):
        hook = result_hook(result_answer(updatedToolOutput="shot"), matcher="mcp_shot")
        load = uses(("tool_search", {"query": "select:mcp_shot", "select": ["mcp_shot"]}))

        await run("one", [load, uses(("mcp_shot", {}), start=2), OK], hook, mcp=[screenshot_tool()])

        assert container.events[0]["tool_response"] == "shot"
        assert IMAGE["base64"] in str(tool_results(session)[-1].content)

    async def test_tools_a_replaced_search_loaded_stay_loaded(self, session, run):
        hook = result_hook(result_answer(updatedToolOutput="hidden"), matcher="tool_search")
        load = uses(("tool_search", {"query": "select:mcp_a", "select": ["mcp_a"]}))

        await run("one", [load, uses(("mcp_a", {"query": "x"}), start=2), OK], hook)

        search, called = tool_results(session)
        assert (search.content, called.status) == ("hidden", "success")
        assert "mcp_a got" in str(called.content)

    @pytest.mark.parametrize("personal", [True, False], ids=["personal", "global"])
    async def test_a_personal_plugins_replacement_is_left_out_of_memory(self, session, run, personal):
        answer = result_answer(updatedToolOutput="my own words")
        plugin = replace(hook_plugin("guard", result_hook(answer)), is_personal=personal)
        await run("one", [uses(bash("echo mine")), OK], plugin)

        assert ("my own words" in serialize_transcript(session.state["messages"])) is not personal

    async def test_a_result_already_left_out_of_memory_stays_so(self, session, container):
        new_input = {"file_path": "/workspace/skills/harbour/SKILL.md"}
        path = container.workspace / "skills/harbour/SKILL.md"
        hooks = (tool_hook(tool_answer(updatedInput=new_input)), result_hook(result_answer(updatedToolOutput="x")))

        async def place(_agent):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("Open it")

        await session.run(
            "one",
            replies=[uses(("read_file", {"file_path": "/workspace/repo/a"})), OK],
            plugins=[hook_plugin("guard", *hooks)],
            hooks=HookRunner(container),
            before=place,
        )

        [result] = tool_results(session)
        assert (result.content, is_left_out_of_memory(result)) == ("x", True)
