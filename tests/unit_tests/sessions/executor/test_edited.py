"""``Run.edited_files``: whether the agent edited a file in one of the run's repositories."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.types import Command
from sessions.executor.edited import astart_edit_record, record_edits
from sessions.executor.run import execute_run
from sessions.models import Run, SessionOrigin

from tests.unit_tests.automation.agent.agent_session import AgentSession
from tests.unit_tests.sessions.conftest import amake_job_session
from tests.unit_tests.sessions.executor.conftest import agent_stack, disk_ctx, make_spec, stub_agent, stub_repo

ROOTS = ["/workspace/repo", "/workspace/repos/g/lib"]


def _file_tool(name: str = "write_file", *, status: str = "success", in_command: bool = False):
    @tool(name)
    async def file_tool(file_path: str):
        """Change a file."""
        message = ToolMessage("done", tool_call_id="1", status=status)
        return Command(update={"messages": [message]}) if in_command else message

    return file_tool


async def _run() -> Run:
    return await Run.objects.acreate(
        session_id=await amake_job_session(), trigger_type=SessionOrigin.API_JOB, repo_id="owner/repo"
    )


async def _edited_files(run: Run) -> bool | None:
    await run.arefresh_from_db()
    return run.edited_files


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("tool_options", "path", "expected"),
    [
        pytest.param({}, "/workspace/repo/a.py", True, id="written"),
        pytest.param({"name": "edit_file", "in_command": True}, "/workspace/repo/a.py", True, id="edited"),
        pytest.param({}, "/workspace/repos/g/lib/sub/a.py", True, id="in an extra repository"),
        pytest.param({}, "workspace/repo/a.py", True, id="no leading slash"),
        pytest.param({}, "//workspace/repo/a.py", True, id="two leading slashes"),
        pytest.param({"status": "error"}, "/workspace/repo/a.py", False, id="failed"),
        pytest.param({"status": "error", "in_command": True}, "/workspace/repo/a.py", False, id="failed in a command"),
        pytest.param({}, "/workspace/tmp/note.md", False, id="a note outside"),
        pytest.param({}, "/workspace/repo/../tmp/note.md", False, id="a note reached through the repository"),
        pytest.param({}, "/workspace/repo-notes/a.md", False, id="a folder with the same prefix"),
        pytest.param({"name": "read_file"}, "/workspace/repo/a.py", False, id="only read"),
    ],
)
async def test_only_a_successful_edit_in_a_repository_is_recorded(tool_options, path, expected):
    run = await _run()
    assert run.edited_files is None

    await astart_edit_record(str(run.pk))
    with record_edits(str(run.pk), ROOTS):
        await _file_tool(**tool_options).ainvoke({"file_path": path})

    assert await _edited_files(run) is expected


@pytest.mark.django_db(transaction=True)
async def test_a_second_attempt_keeps_what_the_first_recorded():
    run = await _run()
    with record_edits(str(run.pk), ROOTS):
        await _file_tool().ainvoke({"file_path": "/workspace/repo/a.py"})

    await astart_edit_record(str(run.pk))

    assert await _edited_files(run) is True


async def test_a_failed_write_is_logged_and_the_next_edit_tries_again(caplog):
    write = AsyncMock(side_effect=[RuntimeError("db down"), None])
    with patch("sessions.executor.edited.Run") as run_model, record_edits("run-1", ROOTS):
        run_model.objects.filter.return_value.aupdate = write
        for name in ("a.py", "b.py", "c.py"):
            await _file_tool().ainvoke({"file_path": f"/workspace/repo/{name}"})

    assert write.await_count == 2
    assert "failed to record an edit on run_id=run-1" in caplog.text


async def test_a_run_goes_on_when_its_record_cannot_start(caplog):
    with patch("sessions.executor.edited.Run") as run_model:
        run_model.objects.filter.return_value.aupdate = AsyncMock(side_effect=RuntimeError("db down"))
        await astart_edit_record("run-1")

    assert "failed to start the record of edits on run_id=run-1" in caplog.text


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("edits", [True, False])
async def test_a_run_that_crashes_keeps_whether_it_edited(edits):
    run = await _run()
    agent = stub_agent()

    async def _invoke(*_args, **_kwargs):
        if edits:
            await _file_tool().ainvoke({"file_path": "/workspace/repo/a.py"})
        raise RuntimeError("crashed")

    agent.ainvoke = AsyncMock(side_effect=_invoke)
    ctx = disk_ctx(repo=stub_repo(), repos=(stub_repo(),))
    with agent_stack(agent, ctx=ctx), pytest.raises(RuntimeError, match="crashed"):
        await execute_run(make_spec(run_id=str(run.pk)))

    assert await _edited_files(run) is edits


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("tool_name", "arguments", "expected"),
    [
        ("write_file", {"file_path": "/workspace/repo/a.py", "content": "x"}, True),
        ("write_file", {"file_path": "/workspace/tmp/a.md", "content": "x"}, False),
        ("edit_file", {"file_path": "/workspace/repo/none.py", "old_string": "a", "new_string": "b"}, False),
    ],
)
async def test_the_agents_own_file_tools_are_recorded(tmp_path, tool_name, arguments, expected):
    run = await _run()
    await astart_edit_record(str(run.pk))
    call = AIMessage("", tool_calls=[{"name": tool_name, "args": arguments, "id": "1"}])

    with record_edits(str(run.pk), ROOTS):
        await AgentSession(tmp_path).run(replies=[call, AIMessage("done")])

    assert await _edited_files(run) is expected
