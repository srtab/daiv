"""What a run's own skills leave for the next run of the session, and for repository memory."""

from __future__ import annotations

import html
import shutil
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.types import Command
from memory.transcript import serialize_transcript
from skills.bundle import SkillText

from automation.agent.memory_marks import is_left_out_of_memory, leave_out_of_memory
from automation.agent.middlewares.skills import SkillsMiddleware
from tests.unit_tests.automation.agent.agent_session import AgentSession, assert_same_prefix
from tests.unit_tests.conftest import folder_catalog, write_skill

if TYPE_CHECKING:
    from pathlib import Path

    from skills.catalog import SkillCatalog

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


@pytest.mark.parametrize(
    ("prompt", "calls"),
    [
        pytest.param("/help", [], id="help"),
        pytest.param("hi", [_call("skill", skill="harbour")], id="skill-call"),
        pytest.param("hi", [_call("skill", skill="unknown")], id="unknown-skill"),
        pytest.param("hi", [_call("read_file", file_path="/workspace/skills/harbour/notes.md")], id="path"),
        pytest.param("hi", [_call("read_file", file_path="/workspace/repo/copy.md")], id="other-path"),
        pytest.param("hi", [_call("ls", path="/workspace/skills")], id="listing"),
    ],
)
async def test_memory_holds_no_skill_list_description_or_text(session, skills, prompt, calls):
    (session.root / "workspace/repo/copy.md").write_text(f"    {PASSAGE}\n")

    memory = await _memory_of(session, folder_catalog(skills), prompt, *calls)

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
