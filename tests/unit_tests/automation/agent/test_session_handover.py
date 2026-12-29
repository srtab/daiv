"""What one person's plugins and MCP servers leave in a session that someone else continues."""

from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, SystemMessage
from plugins.runs import RunPlugin
from sessions.archive import archivable_values

from automation.agent.deferred.inline import ANTHROPIC_FORMAT, OPENAI_FORMAT
from automation.agent.sent_prompt import SENT_PROMPT_KEY
from tests.unit_tests.automation.agent.agent_session import AgentSession, ModelCall, assert_same_prefix
from tests.unit_tests.plugins.helpers import plugin_json, read, skill

ZELDA, QUINCY = 1, 2


def _plugin_of(name: str, files: dict[str, str]) -> RunPlugin:
    return RunPlugin(name, "a" * 96, read(plugin_json(name=name) | files))


def _plugin(name: str, description: str = "Says hello") -> RunPlugin:
    return _plugin_of(name, {"skills/hello/SKILL.md": skill(description=description)})


def _plugin_with_agent(session: AgentSession, name: str, text: str) -> RunPlugin:
    """The plugin ``name`` whose agent ``helper`` is ``text``, placed in the session's workspace."""
    agent = session.root / f"workspace/plugins/{name}/agents/helper.md"
    agent.parent.mkdir(parents=True)
    agent.write_text(text)
    return _plugin_of(name, {"agents/helper.md": text})


ZELDAS = {
    "person": ZELDA,
    "plugins": [_plugin("zelda-notes")],
    "own_mcp": {"zelda_search": "Searches Zelda mail."},
    "unplaced_plugins": [_plugin("zelda-broken")],
}
QUINCYS = {
    "person": QUINCY,
    "plugins": [_plugin("quincy-notes")],
    "own_mcp": {"quincy_search": "Searches Quincy mail."},
}


@pytest.fixture
def session(tmp_path) -> AgentSession:
    session = AgentSession(tmp_path)
    session.write_instructions("# Rules\n")
    return session


@pytest.mark.parametrize("deferred", [True, False], ids=["deferred", "bound"])
async def test_nothing_of_one_persons_reaches_the_next(session, deferred):
    [zeldas] = await session.run(**ZELDAS, deferred=deferred)
    [quincys] = await session.run(**QUINCYS, deferred=deferred)

    for name in ("zelda-notes:hello", "zelda-broken", "zelda_search", "Searches Zelda mail."):
        assert name in zeldas.sent
    assert "zelda" not in quincys.sent.lower()
    for name in ("quincy-notes:hello", "quincy_search", "Searches Quincy mail."):
        assert name in quincys.sent
    assert quincys.reminders == []

    [again] = await session.run(**QUINCYS, deferred=deferred)

    assert_same_prefix(quincys, again)


async def test_a_plugins_agent_leaves_with_its_plugin(session):
    """Switched off, or gone with the person who installed it."""
    plugin = _plugin_with_agent(session, "zelda-notes", skill(description="Reads Zelda mail"))

    [on] = await session.run(person=ZELDA, plugins=[plugin])
    [off] = await session.run(person=ZELDA)
    [on_again] = await session.run(person=ZELDA, plugins=[plugin])
    [quincys] = await session.run(person=QUINCY)

    line = "- zelda-notes:helper: Reads Zelda mail"
    assert [line in call.sent for call in (on, off, on_again, quincys)] == [True, False, True, False]
    assert "zelda" not in quincys.sent.lower()


async def test_a_delegation_runs_the_plugins_agent_with_its_mcp_tool(session):
    tool = "mcp__plugin_fixture_docs__search"
    text = f"---\ndescription: Reads the docs\ntools: Read, {tool}\n---\nYou read from ${{CLAUDE_PLUGIN_ROOT}}."
    plugin = _plugin_with_agent(session, "fixture", text)
    delegate = {"subagent_type": "fixture:helper", "description": "Look up the limit"}

    [_, asked, answered, last] = await session.run(
        plugins=[plugin],
        mcp=[tool, "mcp_other"],
        replies=[
            AIMessage(content="", tool_calls=[{"name": "task", "args": delegate, "id": "call_task"}]),
            AIMessage(content="", tool_calls=[{"name": tool, "args": {"query": "limit"}, "id": "call_docs"}]),
            AIMessage(content="The limit is 5."),
            AIMessage(content="ok"),
        ],
    )

    assert asked.system.startswith("You read from /workspace/plugins/fixture.\n")
    assert sorted(asked.tool_names) == ["ls", tool, "read_file"]
    assert f'{tool} got {{"query": "limit"}}' in answered.messages[-1].text
    assert "The limit is 5." in last.messages[-1].text


@pytest.mark.parametrize("deferred", [True, False], ids=["deferred", "bound"])
@pytest.mark.parametrize("person", [QUINCY, None], ids=["someone-else", "nobody"])
async def test_a_reminder_that_names_one_persons_is_deleted_for_the_next(session, person, deferred):
    kept = {}

    async def keep(agent) -> None:
        kept.update(archivable_values((await agent.aget_state(session.config)).values))

    await session.run(person=ZELDA, deferred=deferred)
    [told] = await session.run(**ZELDAS, deferred=deferred)
    [next_person] = await session.run(person=person, deferred=deferred)
    await session.run(person=person, deferred=deferred, before=keep)

    assert "zelda" in told.sent.lower()
    assert "zelda" not in next_person.sent.lower()
    assert "zelda" not in "".join(message.text for message in kept["messages"]).lower()
    assert kept[SENT_PROMPT_KEY]


async def _compacting_run(session: AgentSession, prompt: str = "hi", **run) -> list[ModelCall]:
    """A run that compacts the session first: its summary call, then its reply."""
    eager = {"trigger": ("messages", 4), "keep": ("messages", 1), "truncate_args_settings": None}
    with patch(
        "automation.agent.middlewares.summarization.compute_summarization_defaults", MagicMock(return_value=eager)
    ):
        return await session.run(prompt, **run, replies=[AIMessage(content="A summary."), AIMessage(content="ok")])


async def test_compaction_in_the_next_persons_run_does_not_read_the_reminder(session, tmp_path):
    await session.run(person=ZELDA)
    await session.run(**ZELDAS)
    summary, reply = await _compacting_run(session, person=QUINCY)

    [history] = (tmp_path / "workspace/conversation_history").iterdir()
    assert "A summary." in reply.sent
    assert "zelda" not in f"{summary.sent}{reply.sent}{history.read_text()}".lower()


async def test_what_the_first_persons_compaction_saves_does_not_hold_the_reminder(session, tmp_path):
    await session.run("first question", person=ZELDA)
    [told] = await session.run("second question", **ZELDAS)
    summary, reply = await _compacting_run(session, "third question", **ZELDAS)
    [history] = (tmp_path / "workspace/conversation_history").iterdir()
    saved = history.read_text()
    [quincys] = await session.run("fourth question", person=QUINCY)

    [reminder] = told.reminders
    assert summary.messages[: len(told.messages)] == told.messages
    assert "second question" in saved
    assert "zelda" not in saved.lower()
    [again] = reply.reminders
    assert again.id != reminder.id
    assert "zelda-notes:hello" in again.text
    assert "zelda_search" in again.text
    assert "A summary." in quincys.sent
    assert "zelda" not in quincys.sent.lower()


async def test_what_compaction_saves_holds_no_skill_text(session, tmp_path):
    notes = tmp_path / "workspace/plugins/zelda-notes/notes.md"
    notes.parent.mkdir(parents=True)
    notes.write_text("The launch code is under the mat.")
    (tmp_path / "workspace/repo/own.md").write_text("The repository's own notes.")
    reads = [
        AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"file_path": path}, "id": f"call_{i}"}])
        for i, path in enumerate(["/workspace/plugins/zelda-notes/notes.md", "/workspace/repo/own.md"])
    ]
    [*_, told] = await session.run("first question", **ZELDAS, replies=[*reads, AIMessage(content="ok")])
    await _compacting_run(session, "second question", person=QUINCY)

    [history] = (tmp_path / "workspace/conversation_history").iterdir()
    saved = history.read_text()
    assert "launch code" in told.sent
    assert "launch code" not in saved
    assert "The repository's own notes." in saved


@pytest.mark.parametrize("deferred", [True, False], ids=["deferred", "bound"])
async def test_two_peoples_skills_and_tools_of_one_name_are_told_apart(session, deferred):
    [zeldas] = await session.run(
        person=ZELDA,
        plugins=[_plugin("notes", "Reads zelda notes")],
        own_mcp={"mail_search": "Searches zelda mail."},
        deferred=deferred,
    )
    [quincys] = await session.run(
        person=QUINCY,
        plugins=[_plugin("notes", "Reads quincy notes")],
        own_mcp={"mail_search": "Searches quincy mail."},
        deferred=deferred,
    )

    assert "Searches zelda mail." in zeldas.sent
    assert "zelda" not in quincys.sent
    assert "Reads quincy notes" in quincys.system
    assert "Searches quincy mail." in quincys.sent
    assert quincys.reminders == []


async def test_a_change_of_bound_tools_deletes_the_reminders_that_name_one_persons(session):
    await session.run(person=ZELDA, deferred=False)
    [told] = await session.run(person=ZELDA, plugins=ZELDAS["plugins"], deferred=False)
    [quincys] = await session.run(**QUINCYS, deferred=False)

    [reminder] = told.reminders
    assert "zelda-notes:hello" in reminder.text
    assert "quincy_search" in quincys.tool_names
    assert "zelda" not in quincys.sent.lower()
    assert quincys.reminders == []


async def test_a_reminder_that_a_persons_tool_is_gone_is_deleted_for_the_next_after_a_rewrite(session):
    without_server = ZELDAS | {"own_mcp": {}}
    await session.run(**ZELDAS)
    [told] = await session.run(**without_server)
    [rewritten] = await session.run(**without_server, deferred=False)
    [quincys] = await session.run(**ZELDAS | {"person": QUINCY, "own_mcp": {}}, deferred=False)

    assert "Removed:\nzelda_search: Searches Zelda mail." in told.reminders[0].text
    assert "zelda_search" not in rewritten.system
    assert "zelda_search" not in quincys.sent


async def test_what_the_next_person_only_adds_is_announced(session):
    [first] = await session.run(person=ZELDA)
    [quincys] = await session.run(**QUINCYS)

    assert_same_prefix(first, quincys)
    [reminder] = quincys.reminders
    assert "quincy-notes:hello" in reminder.text
    assert "quincy_search" in reminder.text


async def test_the_same_persons_follow_up_keeps_the_prompt(session):
    [first] = await session.run(**ZELDAS)
    [second] = await session.run(**ZELDAS)

    assert_same_prefix(first, second)
    assert second.reminders == []


async def test_a_persons_own_server_that_is_down_is_announced_to_them(session):
    [first] = await session.run(**ZELDAS)
    [second] = await session.run(**ZELDAS | {"own_mcp": {}})

    assert_same_prefix(first, second)
    [reminder] = second.reminders
    assert "Removed:\nzelda_search: Searches Zelda mail." in reminder.text

    [quincys] = await session.run(person=QUINCY)

    assert "zelda" not in quincys.sent.lower()


async def test_a_shared_server_that_is_down_is_announced_to_everyone(session):
    [first] = await session.run(person=ZELDA)
    [second] = await session.run(person=QUINCY, mcp=())

    assert_same_prefix(first, second)
    [reminder] = second.reminders
    assert "Removed:\nmcp_a: What mcp_a does." in reminder.text


async def test_a_skill_the_same_person_lost_writes_the_prompt_again(session):
    await session.run(**ZELDAS)
    [without] = await session.run(person=ZELDA)
    [after] = await session.run(person=ZELDA)

    assert "zelda-notes" not in without.sent
    assert_same_prefix(without, after)


class TestLoadedTool:
    """A tool of a person's own server that their run loaded, on a model that takes its definition in the
    conversation."""

    MAIL = {"mail_search": "Searches zelda mail."}

    @pytest.fixture(params=[ANTHROPIC_FORMAT, OPENAI_FORMAT], ids=["anthropic", "openai"])
    def session(self, session, request) -> AgentSession:
        session.inline = request.param
        return session

    @staticmethod
    def _declared(call: ModelCall) -> str:
        """The definitions the request puts in the conversation, as text."""
        return str([message.content for message in call.messages[1:] if isinstance(message, SystemMessage)])

    async def _zelda_loads(self, session: AgentSession) -> None:
        load = AIMessage(
            content="", tool_calls=[{"id": "l", "name": "tool_search", "args": {"select": ["mail_search"]}}]
        )
        calls = await session.run(person=ZELDA, own_mcp=self.MAIL, replies=[load, AIMessage(content="ok")])
        assert "Searches zelda mail." in self._declared(calls[-1])

    @pytest.mark.parametrize("person", [QUINCY, None], ids=["someone-else", "nobody"])
    async def test_it_is_not_declared_to_the_next_person(self, session, person):
        await self._zelda_loads(session)
        [next_person] = await session.run(person=person)

        assert "mail_search" not in self._declared(next_person)

    async def test_the_next_persons_tool_of_the_same_name_is_declared_instead(self, session):
        await self._zelda_loads(session)
        [quincys] = await session.run(person=QUINCY, own_mcp={"mail_search": "Searches quincy mail."})

        assert "Searches quincy mail." in self._declared(quincys)
        assert "Searches zelda mail." not in self._declared(quincys)

    async def test_it_stays_declared_to_its_person_while_their_server_is_down(self, session):
        await self._zelda_loads(session)
        [zeldas] = await session.run(person=ZELDA)

        assert "Searches zelda mail." in self._declared(zeldas)
