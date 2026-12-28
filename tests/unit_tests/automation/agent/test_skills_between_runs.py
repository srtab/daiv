"""What a run's own skills leave for the next run of the session, and for repository memory."""

from __future__ import annotations

import html
import shutil
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.types import Command
from memory.transcript import serialize_transcript
from skills.bundle import SkillText
from skills.catalog import SkillCatalog, SkillOrigin
from skills.constants import BUILTIN_SKILLS_PATH, CODE_REVIEW_SKILL

from automation.agent.memory_marks import is_left_out_of_memory, leave_out_of_memory
from automation.agent.middlewares.skills import SkillsMiddleware
from automation.agent.workspace.session import SandboxAcquisition, SandboxSession, acquire_sandbox
from codebase.base import GitPlatform, Scope
from tests.unit_tests.automation.agent.agent_session import AgentSession, assert_same_prefix
from tests.unit_tests.conftest import ShellSandboxClient, disabled_catalog, folder_catalog, sandbox_spec, write_skill

if TYPE_CHECKING:
    from pathlib import Path

    from langchain_core.messages import AnyMessage

PASSAGE = "The launch code is kept by the harbour master and never written down."


@pytest.fixture(autouse=True)
def record_invocation():
    with patch("automation.agent.middlewares.skills.record_invocation", AsyncMock()) as record:
        yield record


@pytest.fixture
def session(tmp_path) -> AgentSession:
    session = AgentSession(tmp_path / "root")
    session.write_instructions("# Rules\n")
    return session


@pytest.fixture
def skills(tmp_path) -> Path:
    root = tmp_path / "skills"
    write_skill(root, "harbour", "Opens the harbour", {"notes.md": f"# Notes\n\n{PASSAGE}\n"})
    return root


def _replace(root: Path, name: str, *skill) -> None:
    shutil.rmtree(root / name)
    write_skill(root, name, *skill)


def _personal(root: Path, person: int) -> SkillCatalog:
    """The catalog of a run that acts for ``person``, whose own skills are the folders of ``root``."""
    skills = folder_catalog(root).entries
    return SkillCatalog(
        tuple(replace(skill, origin=SkillOrigin.PERSONAL, skill_id=person, owner_id=person) for skill in skills),
        person_id=person,
    )


def _call(name: str, **args) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"call_{name}"}])


async def _memory_of(session: AgentSession, skills: SkillCatalog, prompt: str = "hi", *calls: AIMessage) -> str:
    """What the memory model would read of a run that makes ``calls``."""
    kept = {}

    async def keep(agent) -> None:
        kept["messages"] = (await agent.aget_state(session.config)).values["messages"]

    await session.run(prompt, skills=skills, replies=[*calls, AIMessage(content="All done here")])
    await session.run("next", skills=skills, before=keep)
    return serialize_transcript(kept["messages"])


async def test_each_run_is_told_of_the_skills_it_has(session, skills, tmp_path):
    [first] = await session.run(skills=folder_catalog(skills))
    [same] = await session.run(skills=folder_catalog(skills))
    _replace(skills, "harbour", "Closes the harbour")
    [replaced] = await session.run(skills=folder_catalog(skills))
    [deleted] = await session.run()

    assert "Opens the harbour" in first.system
    assert_same_prefix(first, same)
    assert "Closes the harbour" in replaced.sent
    assert "Opens the harbour" not in replaced.sent
    assert "harbour" not in deleted.sent


async def test_a_mounted_skill_that_does_not_load_is_warned_about_until_it_does(session, tmp_path):
    root = tmp_path / "skills"
    (root / "broken").mkdir(parents=True)

    [warned] = await session.run(skills=folder_catalog(root))
    _replace(root, "broken", "Works now")
    [fixed] = await session.run(skills=folder_catalog(root))

    assert "Cannot load skill 'broken': no readable SKILL.md" in html.unescape(warned.system)
    assert "Works now" in fixed.sent
    assert "no readable SKILL.md" not in fixed.sent
    assert str(tmp_path) not in warned.sent


@pytest.mark.parametrize("theirs", [None, "Closes the harbour"], ids=["none", "another-of-that-name"])
async def test_the_next_persons_run_gets_nothing_of_the_ones_before(session, skills, tmp_path, theirs):
    if theirs is None:
        (tmp_path / "theirs").mkdir()
    else:
        write_skill(tmp_path / "theirs", "harbour", theirs)
    [before] = await session.run(skills=_personal(skills, 1), person=1)

    [after] = await session.run(skills=_personal(tmp_path / "theirs", 2), person=2)

    assert "Opens the harbour" in before.sent
    assert "Opens the harbour" not in after.sent
    assert ("harbour" in after.sent, "Closes the harbour" in after.sent) == (theirs is not None, theirs is not None)


async def test_anothers_skill_answers_as_an_unknown_name(session, skills, tmp_path):
    (tmp_path / "none").mkdir()
    await session.run(skills=_personal(skills, 1), person=1)
    replies = [_call("skill", skill="harbour"), _call("skill", skill="unknown"), AIMessage(content="ok")]

    calls = await session.run(skills=_personal(tmp_path / "none", 2), person=2, replies=replies)

    theirs, unknown = (call.messages[-1].text for call in calls[1:])
    assert theirs.replace("harbour", "unknown") == unknown


@pytest.mark.parametrize("catalog", [folder_catalog, lambda root: _personal(root, 1)], ids=["shared", "personal"])
@pytest.mark.parametrize(
    ("prompt", "calls"),
    [
        pytest.param("/help", [], id="help"),
        pytest.param("hi", [_call("skill", skill="harbour")], id="skill-call"),
        pytest.param("hi", [_call("skill", skill="unknown")], id="unknown-skill"),
        pytest.param("hi", [_call("read_file", file_path="/workspace/skills/harbour/notes.md")], id="path"),
        pytest.param("hi", [_call("read_file", file_path="workspace/skills/harbour/notes.md")], id="relative-path"),
        pytest.param("hi", [_call("read_file", file_path="/workspace/repo/copy.md")], id="other-path"),
        pytest.param("hi", [_call("ls", path="/workspace/skills")], id="listing"),
        pytest.param("hi", [_call("read_file", file_path="/workspace/plugins/tides/harbour.md")], id="plugin-file"),
    ],
)
async def test_memory_holds_no_skill_list_description_or_text(session, skills, prompt, calls, catalog):
    (session.root / "workspace/repo/copy.md").write_text(f"    {PASSAGE}\n")
    (session.root / "workspace/plugins/tides").mkdir(parents=True)
    (session.root / "workspace/plugins/tides/harbour.md").write_text("Where the harbour is.\n")

    memory = await _memory_of(session, catalog(skills), prompt, *calls)

    assert f"[human] {prompt}" in memory
    assert "harbour" not in memory
    assert "unknown" not in memory


async def test_memory_keeps_the_other_results(session, skills):
    (session.root / "workspace/repo/own.md").write_text("The repository's own notes, which are not in any skill.\n")

    memory = await _memory_of(
        session, folder_catalog(skills), "hi", _call("read_file", file_path="/workspace/repo/own.md")
    )

    assert "The repository's own notes" in memory
    assert "[ai] All done here" in memory


async def test_an_offloaded_skill_file_stays_out_of_memory_when_read_back(session, skills):
    lines = "\n".join(f"{PASSAGE} ({i})" for i in range(3000))
    _replace(skills, "harbour", "Opens the harbour", {"notes.md": lines})

    async def dump() -> tuple[list[dict[str, str]], None]:
        """Print the copy."""
        return [{"type": "text", "text": lines}], None

    tool = StructuredTool.from_function(coroutine=dump, name="mcp_dump", response_format="content_and_artifact")
    calls = await session.run(
        skills=folder_catalog(skills), mcp=[tool], deferred=False, replies=[_call("mcp_dump"), AIMessage(content="ok")]
    )
    offloaded = calls[-1].messages[-1].text
    assert "large_tool_results" in offloaded
    path = next(word.strip("`'\"") for word in offloaded.split() if "large_tool_results/" in word)

    memory = await _memory_of(session, folder_catalog(skills), "again", _call("read_file", file_path=path))

    assert "[human] again" in memory
    assert "launch code" not in memory


class TestKeptSandbox:
    """What a long result leaves in the container a session keeps, for whoever continues the session."""

    LINES = "\n".join(f"{PASSAGE} ({i})" for i in range(3000))
    ZELDA, QUINCY = 1, 2

    async def _long_result(self, session: AgentSession, text: str, *, delegated: bool = False, **run) -> str:
        """The file that a run of Zelda's, or its subagent, saves the result ``text`` to."""

        async def dump() -> tuple[list[dict[str, str]], None]:
            """Print it."""
            return [{"type": "text", "text": text}], None

        tool = StructuredTool.from_function(coroutine=dump, name="mcp_dump", response_format="content_and_artifact")
        replies = [_call("mcp_dump"), AIMessage(content="ok")]
        if delegated:
            task = _call("task", subagent_type="general-purpose", description="Dump it")
            replies = [task, *replies, AIMessage(content="ok")]
        calls = await session.run(person=self.ZELDA, mcp=[tool], deferred=False, replies=replies, **run)
        answered = calls[-2 if delegated else -1].messages[-1].text
        return next(word for word in answered.split() if "large_tool_results/" in word)

    async def _continue_as(self, session: AgentSession, person: int | None) -> None:
        """Hand the container on, as the executor does before it builds the agent."""
        client = ShellSandboxClient(session.root / "workspace")
        client.add_running_session("kept")
        sandbox = SandboxSession(client, sandbox_spec())
        ctx = MagicMock(skills=SkillCatalog(), acting_user_id=person)
        kept = {"session_id": "kept", "sandbox_fingerprint": sandbox.fingerprint, "sandbox_person": str(self.ZELDA)}

        await acquire_sandbox(sandbox, ctx, kept)

        assert sandbox.acquisition is SandboxAcquisition.WARM

    async def _read(self, session: AgentSession, path: str, person: int | None, **run) -> tuple[str, str]:
        """What a run of ``person`` that reads ``path`` gets, and what memory gets of that run."""
        replies = [_call("read_file", file_path=path), AIMessage(content="All done here")]
        calls = await session.run("again", person=person, replies=replies, **run)
        thread = calls[-1].messages
        start = max(i for i, message in enumerate(thread) if message.text == "again")
        return thread[-1].text, serialize_transcript(thread[start:])

    @pytest.mark.parametrize("delegated", [False, True], ids=["main-agent", "subagent"])
    @pytest.mark.parametrize("person", [QUINCY, None], ids=["someone-else", "nobody"])
    async def test_the_next_person_cannot_read_a_long_result_that_holds_a_skill(
        self, session, skills, person, delegated
    ):
        _replace(skills, "harbour", "Opens the harbour", {"notes.md": self.LINES})
        run = {"skills": _personal(skills, self.ZELDA), "delegated": delegated}
        path = await self._long_result(session, self.LINES, **run)
        assert (session.root / path.lstrip("/")).is_file()

        await self._continue_as(session, person)
        result, memory = await self._read(session, path, person)

        assert "launch code" not in result
        assert "[human] again" in memory
        assert "launch code" not in memory

    async def test_the_same_person_reads_it_back_and_memory_does_not(self, session, skills):
        """Also once the skill is gone, when nothing but the file's place tells what it holds."""
        _replace(skills, "harbour", "Opens the harbour", {"notes.md": self.LINES})
        path = await self._long_result(session, self.LINES, skills=_personal(skills, self.ZELDA))

        await self._continue_as(session, self.ZELDA)
        result, memory = await self._read(session, path, self.ZELDA)

        assert "launch code" in result
        assert "[human] again" in memory
        assert "launch code" not in memory

    async def test_the_scratchpad_is_emptied_for_the_next_person_alone(self, session):
        copied = session.root / "workspace/tmp/notes.md"
        copied.parent.mkdir()
        copied.write_text(PASSAGE)

        await self._continue_as(session, self.ZELDA)
        assert copied.is_file()

        await self._continue_as(session, self.QUINCY)
        assert list((session.root / "workspace/tmp").iterdir()) == []

    async def test_the_next_person_reads_a_long_result_without_skill_text(self, session, skills):
        path = await self._long_result(
            session, "A line of the build log.\n" * 5000, skills=_personal(skills, self.ZELDA)
        )

        await self._continue_as(session, self.QUINCY)
        result, memory = await self._read(session, path, self.QUINCY)

        assert "A line of the build log." in result
        assert "A line of the build log." in memory


@pytest.mark.parametrize(("answer", "kept"), [(f"It says: {PASSAGE}", False), ("The harbour is open", True)])
async def test_memory_leaves_out_a_subagents_answer_that_quotes_a_skill(answer, kept):
    text = SkillText()
    text.add(PASSAGE.encode())
    middleware = SkillsMiddleware(backend=MagicMock(), sources=[], skill_text=text)
    call = _call("task", description="Ask the harbour master")
    result = Command(update={"messages": [ToolMessage(answer, tool_call_id="call_task")]})

    await middleware.awrap_tool_call(MagicMock(tool_call=call.tool_calls[0], state={}), AsyncMock(return_value=result))

    assert (answer in serialize_transcript([call, *result.update["messages"]])) is kept


def test_a_mark_survives_a_copy_of_the_message():
    message = ToolMessage("text", tool_call_id="c")
    assert not is_left_out_of_memory(message)

    leave_out_of_memory(message)

    assert is_left_out_of_memory(message.model_copy(update={"content": "offloaded"}))


class TestDisabled:
    SHARED = "`/harbour` is disabled, so I didn’t run it. An admin can turn it on again."

    async def _last_message(self, session: AgentSession, prompt: str, **run) -> tuple[list, AnyMessage]:
        """The run's model calls, and the message its thread ends with."""
        kept = {}
        calls = await session.run(prompt, **run)

        async def keep(agent) -> None:
            kept["messages"] = (await agent.aget_state(session.config)).values["messages"]

        await session.run("next", before=keep)
        return calls, kept["messages"][-1]

    @pytest.mark.parametrize("platform", [GitPlatform.GITLAB, GitPlatform.GITHUB])
    @pytest.mark.parametrize("prompt", ["/harbour", "/HARBOUR at noon", "@daiv /harbour\nCheck the tides"])
    async def test_a_run_asked_for_one_alone_is_answered_without_the_model(self, session, skills, platform, prompt):
        session.platform = platform

        calls, reply = await self._last_message(
            session, prompt, skills=disabled_catalog(folder_catalog(skills)), scope=Scope.MERGE_REQUEST
        )

        assert (calls, reply.text) == ([], self.SHARED)

    @pytest.mark.parametrize(
        "prompt", ["@daiv rename it. Then @daiv /harbour", "@daiv /harbour\n@daiv /tides", "/harbour\n/tides"]
    )
    async def test_other_work_in_the_same_message_keeps_the_run_going(self, session, skills, prompt):
        assert len(await session.run(prompt, skills=disabled_catalog(folder_catalog(skills)))) == 1

    async def test_a_persons_own_is_theirs_to_turn_on(self, session, skills):
        calls, reply = await self._last_message(session, "/harbour", skills=disabled_catalog(_personal(skills, 1)))

        assert (calls, reply.text) == ([], "`/harbour` is disabled, so I didn’t run it.")

    async def test_another_persons_is_an_unknown_name(self, session, skills):
        theirs = replace(disabled_catalog(_personal(skills, 2)), person_id=1)

        assert len(await session.run("/harbour", skills=theirs)) == 1

    async def test_the_repositorys_own_of_the_name_runs(self, session, skills):
        write_skill(session.root / "workspace/repo/.agents/skills", "harbour", "The repository's harbour")

        [call] = await session.run("/harbour", skills=disabled_catalog(folder_catalog(skills)))

        assert "The repository's harbour" in call.system

    async def test_every_request_naming_one_gets_a_reply_for_each_name(self, session, skills):
        write_skill(skills, "tides", "Reads the tides")

        calls, reply = await self._last_message(
            session,
            "/harbour and the rest",
            skills=disabled_catalog(folder_catalog(skills)),
            requests=("/harbour", "@daiv /tides", "/harbour now"),
        )

        assert calls == []
        assert reply.text == f"{self.SHARED}\n\n{self.SHARED.replace('harbour', 'tides')}"

    @pytest.mark.parametrize("other", ["Fix the tests", "", "/unknown"])
    async def test_another_request_keeps_the_run_going_and_the_tool_says_it_is_disabled(self, session, skills, other):
        calls = await session.run(
            "/harbour",
            skills=disabled_catalog(folder_catalog(skills)),
            requests=("/harbour", other),
            replies=[_call("skill", skill="harbour"), AIMessage(content="ok")],
        )

        answer = calls[1].messages[-1].text
        assert answer.startswith("error: Skill 'harbour' is disabled, so it can't run.")
        assert "An admin can turn it on again on the Skills page." in answer

    async def test_a_session_that_used_one_is_told_it_is_gone(self, session, skills):
        [before] = await session.run(skills=folder_catalog(skills))
        [after] = await session.run(skills=disabled_catalog(folder_catalog(skills)))

        assert "Opens the harbour" in before.sent
        assert "harbour" not in after.sent

    async def test_a_session_loses_the_review_subagents_with_the_skill(self, session):
        review = replace(folder_catalog(BUILTIN_SKILLS_PATH), warnings=())
        review = replace(review, entries=tuple(skill for skill in review.entries if skill.name == CODE_REVIEW_SKILL))

        [before] = await session.run(skills=review)
        [after] = await session.run(skills=disabled_catalog(review))

        assert "cr-security" in before.sent
        assert "cr-security" not in after.sent

    async def test_the_reply_stays_out_of_repository_memory(self, session, skills):
        _calls, reply = await self._last_message(session, "/harbour", skills=disabled_catalog(folder_catalog(skills)))

        assert is_left_out_of_memory(reply)
