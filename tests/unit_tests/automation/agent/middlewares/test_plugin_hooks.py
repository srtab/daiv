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

from automation.agent.events import ASSISTANT_MESSAGE_EVENT
from automation.agent.hooks.replies import ENDED_BY_ANOTHER, PromptHooksNeverStartedError, hook_reply
from automation.agent.hooks.runner import HookRunner
from automation.agent.hooks.texts import HOOK_TEXT_KWARG, HookTexts
from automation.agent.middlewares.plugin_hooks import PluginHooksMiddleware, session_hooks_without
from automation.agent.synthetic import ISSUE_CONTEXT_KIND, synthetic_message
from automation.agent.utils import final_assistant_text
from automation.signals import message_blocked
from codebase.base import Scope
from tests.unit_tests.automation.agent.agent_session import AgentSession, assert_same_prefix
from tests.unit_tests.automation.agent.hooks.container import HookContainer, hook_plugin, prompt_hook, status_error
from tests.unit_tests.conftest import FakeWorkspace, disabled_catalog, folder_catalog, write_skill
from tests.unit_tests.translation_stub import catalog, shipped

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
