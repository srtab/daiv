from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from skills.catalog import CatalogSkill, SkillCatalog, SkillOrigin
from skills.files import SkillFolder

from automation.agent.context import RuntimeCtx
from automation.agent.events import ASSISTANT_MESSAGE_EVENT
from automation.agent.middlewares.slash_commands import SlashCommandMiddleware, resets_thread, skips_sandbox
from automation.agent.synthetic import ISSUE_CONTEXT_KIND, synthetic_message
from codebase.base import Scope
from codebase.repo_config import RepositoryConfig
from core.constants import BOT_NAME
from core.models import LoadStatus
from slash_commands.actions.help import HelpSlashCommand
from slash_commands.parser import SlashCommandCommand
from tests.unit_tests.conftest import agent_settings
from tests.unit_tests.translation_stub import catalog, shipped


def _runtime(*, scope=Scope.GLOBAL, bot_username="daiv", replies_on_platform=False):
    rt = MagicMock()
    rt.context.scope = scope
    rt.context.replies_on_platform = replies_on_platform
    rt.context.has_public_reply = RuntimeCtx.has_public_reply.fget(rt.context)
    rt.context.bot_username = bot_username
    rt.context.repository.slug = "group/repo"
    rt.context.issue = None
    rt.context.merge_request = None
    return rt


def _command_stub(*, resets_thread=False, **execute_kwargs):
    """A registered command whose ``execute_for_agent`` behaves as the mock kwargs describe."""
    command = MagicMock()
    command.resets_thread = resets_thread
    command.execute_for_agent = AsyncMock(**execute_kwargs)
    return command


async def _run_command(*, raw, commands, skills=None, own=(), scope=Scope.GLOBAL, replies_on_platform=False):
    """Drive ``abefore_agent`` past the parser with the registry and skill list stubbed.

    The command stubs stay addressable through the ``commands`` passed in; the dispatched events
    through the ``emit_custom_event`` fixture.
    """
    mw = SlashCommandMiddleware(subagents=[])
    parsed = SlashCommandCommand(raw=raw, command=raw.removeprefix("/"), args=[])
    with (
        patch.object(mw, "_extract_slash_command", return_value=parsed),
        patch("automation.agent.middlewares.slash_commands.slash_command_registry") as registry,
    ):
        registry.get_commands.return_value = [MagicMock(return_value=c) for c in commands]
        runtime = _runtime(scope=scope, replies_on_platform=replies_on_platform)
        runtime.context.skills = SkillCatalog(
            tuple(
                CatalogSkill(name, SkillOrigin.BUILTIN, description, SkillFolder(Path(name)))
                for name, description in (skills or {}).items()
            )
            + own,
            person_id=7,
        )
        return await mw.abefore_agent({"messages": [HumanMessage(content=raw)]}, runtime, {"cfg": 1})


async def test_no_slash_command_returns_none():
    mw = SlashCommandMiddleware(subagents=[])
    state = {"messages": [HumanMessage(content="just a question")]}
    assert await mw.abefore_agent(state, _runtime(), {}) is None


async def test_executes_builtin_command_and_jumps_to_end(emit_custom_event):
    command = _command_stub(return_value="help text")
    result = await _run_command(raw="/help", commands=[command], skills={"x": "d"})

    assert result["jump_to"] == "end"
    assert isinstance(result["messages"][-1], AIMessage)
    assert result["messages"][-1].content == "help text"
    # A non-resetting command must NOT touch active_skill_mode (SkillsMiddleware clears it on follow-up).
    assert "active_skill_mode" not in result
    # /help got the run's own skills
    assert command.execute_for_agent.await_args.kwargs["available_skills"] == {"x": "d"}
    assert command.execute_for_agent.await_args.kwargs["available_subagents"] == []


async def test_resets_thread_prepends_remove_all(emit_custom_event):
    command = _command_stub(return_value="cleared", resets_thread=True)
    result = await _run_command(raw="/clear", commands=[command], scope=Scope.ISSUE)

    assert result["jump_to"] == "end"
    assert getattr(result["messages"][0], "id", None) == REMOVE_ALL_MESSAGES
    # A thread reset must also clear active_skill_mode, else a read-only skill stays stuck on the
    # fresh thread (history is wiped, so SkillsMiddleware's clear-on-followup can never fire).
    assert result["active_skill_mode"] is None
    assert result["active_skill_model"] is None
    assert result["sent_prompt"] is None
    assert result["loaded_tool_names"] is None
    assert result["session_hooks"] == {"cleared": True, "plugins": {}}
    assert result["active_skill_thinking_level"] is None


async def test_command_failure_jumps_to_end_with_error_message(emit_custom_event):
    command = _command_stub(side_effect=RuntimeError("boom"))
    result = await _run_command(raw="/help", commands=[command])

    assert result["jump_to"] == "end"
    assert "Failed to execute `/help`." in result["messages"][-1].content
    # The failure reply streams like any other, else the turn reports the error only on reload.
    assert emit_custom_event.await_args.args[1]["message"] == "Failed to execute `/help`."


async def test_unknown_command_falls_through_without_jump(emit_custom_event):
    """An unregistered command must NOT short-circuit — it falls through so the agent handles it."""
    result = await _run_command(raw="/nope", commands=[])

    assert result is None
    emit_custom_event.assert_not_awaited()


async def test_ambiguous_command_falls_through_without_executing(emit_custom_event):
    """More than one command for the same name is ambiguous — fall through, do not execute either."""
    first, second = _command_stub(), _command_stub()
    result = await _run_command(raw="/demo", commands=[first, second])

    assert result is None
    first.execute_for_agent.assert_not_awaited()
    second.execute_for_agent.assert_not_awaited()


async def test_reply_is_streamed_so_the_chat_turn_is_not_empty(emit_custom_event):
    """A slash command answers from a state update, never from the model, so nothing synthesizes
    TEXT_MESSAGE_* frames for it — without this event the chat turn paints empty."""
    command = _command_stub(return_value="### Available Sub-Agents")
    result = await _run_command(raw="/agents", commands=[command])

    name, payload = emit_custom_event.await_args.args
    assert name == ASSISTANT_MESSAGE_EVENT
    assert payload["message"] == "### Available Sub-Agents"
    # The hook is handed a config; pass it rather than resolving the ambient one.
    assert emit_custom_event.await_args.kwargs["config"] == {"cfg": 1}
    assert result["messages"][-1].id == payload["message_id"]


def test_extract_slash_command_requires_human_message():
    mw = SlashCommandMiddleware(subagents=[])
    assert mw._extract_slash_command([AIMessage(content="hello")], "daiv") is None


def test_extract_slash_command_skips_blank_content():
    mw = SlashCommandMiddleware(subagents=[])
    assert mw._extract_slash_command([HumanMessage(content="  \n\t ")], "daiv") is None


def test_extract_slash_command_parses_multimodal_content():
    mw = SlashCommandMiddleware(subagents=[])
    messages = [
        HumanMessage(
            content=[
                {"type": "text", "text": "@daiv /help arg1"},
                {"type": "image_url", "image_url": {"url": "https://example.com/demo.png"}},
            ]
        )
    ]
    result = mw._extract_slash_command(messages, "daiv")
    assert result is not None
    assert result.command == "help"
    assert result.args == ["arg1"]
    assert result.raw == "@daiv /help arg1"


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        pytest.param([HumanMessage(content="/help")], True, id="builtin"),
        pytest.param([HumanMessage(content="/agents")], False, id="reads-the-repository"),
        pytest.param([HumanMessage(content="/no-such-command")], False, id="unknown"),
        pytest.param([HumanMessage(content="fix the bug")], False, id="no-command"),
        pytest.param([], False, id="no-messages"),
    ],
)
def test_skips_sandbox_only_for_a_builtin_command_that_does_not_read_the_repository(messages, expected):
    assert skips_sandbox(messages, _runtime().context, agent_settings()) is expected


@pytest.mark.parametrize(
    ("predicate", "command", "scope"),
    [
        pytest.param(skips_sandbox, "/help", Scope.GLOBAL, id="skips-sandbox"),
        pytest.param(resets_thread, "/clear", Scope.ISSUE, id="resets-thread"),
    ],
)
def test_no_builtin_command_counts_when_the_repository_turns_slash_commands_off(predicate, command, scope):
    """No middleware answers the command then, so the agent loop runs: it needs the sandbox and keeps the thread."""
    settings = agent_settings(repo=RepositoryConfig(slash_commands={"enabled": False}))

    assert predicate([HumanMessage(content=command)], _runtime(scope=scope).context, settings) is False


@pytest.mark.parametrize(
    ("text", "scope", "expected"),
    [
        pytest.param("@daiv /clear", Scope.ISSUE, True, id="clear"),
        pytest.param("/clear", Scope.MERGE_REQUEST, True, id="bare-clear"),
        pytest.param("@daiv /help", Scope.ISSUE, False, id="keeps-the-thread"),
        pytest.param("/clear", Scope.GLOBAL, False, id="not-in-scope"),
        pytest.param("clear the cache", Scope.ISSUE, False, id="no-command"),
    ],
)
def test_resets_thread_only_for_a_builtin_command_that_resets_it(text, scope, expected):
    assert resets_thread([HumanMessage(content=text)], _runtime(scope=scope).context, agent_settings()) is expected


def test_slash_command_ignores_commands_inside_the_issue_message():
    issue = synthetic_message("<issue>@daiv /clear and start over</issue>", kind=ISSUE_CONTEXT_KIND)
    messages = [issue, HumanMessage(content="/plan address the issue #42")]

    result = SlashCommandMiddleware(subagents=[])._extract_slash_command(messages, "daiv")

    assert result is not None
    assert result.command == "plan"


def test_slash_command_ignores_a_synthetic_message_that_ends_the_thread():
    changed_issue = synthetic_message("@daiv /clear", kind="issue_context", message_id="issue-context-42-abc")
    messages = [HumanMessage(content="Fix issue 42"), AIMessage(content="done"), changed_issue]

    assert SlashCommandMiddleware(subagents=[])._extract_slash_command(messages, "daiv") is None


@pytest.mark.parametrize(
    ("scope", "replies_on_platform", "language"),
    [
        (Scope.ISSUE, False, "pt"),
        (Scope.MERGE_REQUEST, False, "pt"),
        (Scope.GLOBAL, True, "pt"),
        (Scope.GLOBAL, False, "en"),
    ],
    ids=["issue", "merge-request", "inbox-reply-on-the-platform", "web-chat"],
)
async def test_help_replies_in_the_instance_default_on_the_platform_and_english_in_web_chat(
    emit_custom_event, platform, portuguese_default, scope, replies_on_platform, language
):
    entries = shipped("slash_commands")
    command = HelpSlashCommand(scope=scope, repo_id="group/repo", bot_username="daiv")

    with catalog(entries, code="pt"):
        result = await _run_command(
            raw="/help", commands=[command], scope=scope, replies_on_platform=replies_on_platform
        )

    heading = entries["%(bot_name)s Slash Commands"] if language == "pt" else "%(bot_name)s Slash Commands"
    assert f"### 🤖 {heading % {'bot_name': BOT_NAME}}" in result["messages"][-1].content


@pytest.mark.parametrize(
    ("scope", "replies_on_platform", "lists_own"),
    [
        (Scope.ISSUE, False, False),
        (Scope.MERGE_REQUEST, False, False),
        (Scope.GLOBAL, True, False),
        (Scope.GLOBAL, False, True),
    ],
    ids=["issue", "merge-request", "reply-on-the-platform", "chat"],
)
async def test_help_lists_a_persons_own_skills_only_where_they_alone_read_it(
    emit_custom_event, platform, scope, replies_on_platform, lists_own
):
    command = HelpSlashCommand(scope=scope, repo_id="group/repo", bot_username="daiv")
    own = CatalogSkill("release-notes", SkillOrigin.PERSONAL, "My notes", SkillFolder(Path("x")), owner_id=7)

    result = await _run_command(
        raw="/help",
        commands=[command],
        skills={"plan": "Plans"},
        own=(own,),
        scope=scope,
        replies_on_platform=replies_on_platform,
    )

    reply = result["messages"][-1].content
    assert "/plan" in reply
    assert ("/release-notes" in reply, "My notes" in reply) == (lists_own, lists_own)


async def test_help_leaves_out_a_disabled_skill(emit_custom_event):
    off = CatalogSkill(
        "release-notes", SkillOrigin.UPLOADED, "", SkillFolder(Path("release-notes")), status=LoadStatus.DISABLED
    )
    command = HelpSlashCommand(scope=Scope.GLOBAL, repo_id="", bot_username="daiv")

    result = await _run_command(raw="/help", commands=[command], skills={"plan": "Plans"}, own=(off,))

    assert "/plan" in result["messages"][-1].content
    assert "/release-notes" not in result["messages"][-1].content


async def test_a_failed_command_says_so_in_the_instance_default_on_the_platform(emit_custom_event, portuguese_default):
    command = _command_stub(side_effect=RuntimeError("boom"))

    with catalog({"Failed to execute `%(command)s`.": "Falhou `%(command)s`."}, code="pt"):
        result = await _run_command(raw="/help", commands=[command], scope=Scope.MERGE_REQUEST)

    assert result["messages"][-1].content == "Falhou `/help`."
