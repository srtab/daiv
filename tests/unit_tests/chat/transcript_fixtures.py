"""Turn, segment and setup-list builders shaped like ``build_turns``, ``annotate_transcript`` and
``SetupProgress.as_dict`` output."""

from __future__ import annotations

import json
from typing import Any

from automation.agent.questions import QUESTION_DELIVERED
from core.constants import CANCELLED_BY_USER_MESSAGE, RUN_FAILED_MESSAGE

SENT = "2026-10-29T10:00:00+00:00"
STARTED = "2026-10-29T10:00:01+00:00"
ENDED = "2026-10-29T10:03:13+00:00"


def user(turn_id: str, *, started_at: str | None = STARTED, pending: bool = False) -> dict[str, Any]:
    turn = {"id": turn_id, "role": "user", "segments": [text("go")], "run_id": f"run-{turn_id}", "sent_at": SENT}
    if started_at is not None:
        turn["started_at"] = started_at
    if pending:
        turn["pending"] = True
    return turn


def asst(turn_id: str, *segs: dict[str, Any], streaming: bool = False, received_at: str | None = ENDED) -> dict:
    turn = {"id": turn_id, "role": "assistant", "segments": list(segs)}
    if streaming:
        turn["streaming"] = True
    if received_at is not None:
        turn["received_at"] = received_at
    return turn


def text(s: str) -> dict[str, Any]:
    return {"type": "text", "content": s}


def thinking(status: str = "done") -> dict[str, Any]:
    seg = {"type": "thinking", "content": "Considering the options."}
    if status != "done":
        seg["status"] = status
    return seg


def mcp_server(name: str, **fields: Any) -> dict[str, Any]:
    """An MCP server as ``ComposerTools.server_payload`` gives it to the transcript."""
    row = {"name": name, "label": name, "tool_prefix": f"{name}_", "icon": "", "synced": True, "read_only_tools": []}
    return row | fields


def tool_call(call_id: str, name: str, args: dict, *, result: str | None, status: str = "done") -> dict[str, Any]:
    args_str = json.dumps(args)
    return {"type": "tool_call", "id": call_id, "name": name, "args": args_str, "result": result, "status": status}


def read(call_id: str, *, path: str = "/workspace/repo/x", result: str | None = "1  x", status: str = "done") -> dict:
    return tool_call(call_id, "read_file", {"file_path": path}, result=result, status=status)


def grep(call_id: str, *, status: str = "done") -> dict[str, Any]:
    return tool_call(call_id, "grep", {"pattern": "foo"}, result="x.py" if status == "done" else None, status=status)


def bash(call_id: str, *, command: str = "pytest", exit_code: int = 0, status: str = "done") -> dict[str, Any]:
    outcome = {"commands": [{"command": command, "exit_code": exit_code, "output": ""}], "files_changed": []}
    result = json.dumps(outcome) if status == "done" else None
    return tool_call(call_id, "bash", {"command": command}, result=result, status=status)


def gitlab(call_id: str, *, status: str = "done") -> dict[str, Any]:
    result = "ok" if status == "done" else None
    return tool_call(call_id, "gitlab", {"subcommand": "mr view"}, result=result, status=status)


def subagent(call_id: str, *, status: str = "done") -> dict[str, Any]:
    args = {"description": "Review", "subagent_type": "cr-correctness"}
    return tool_call(call_id, "task", args, result="ok" if status == "done" else None, status=status)


def edit(call_id: str, old: str, new: str) -> dict[str, Any]:
    args = {"file_path": "/workspace/repo/x.py", "old_string": old, "new_string": new}
    return tool_call(call_id, "edit_file", args, result="Successfully replaced 1 instance.")


def publish(call_id: str) -> dict[str, Any]:
    artifact_id = f"art-{call_id}"
    result = {
        "status": "published",
        "id": artifact_id,
        "title": "Report",
        "kind": "markdown",
        "size": 10,
        "url": f"/artifacts/{artifact_id}/",
    }
    return tool_call(call_id, "publish_artifact", {"path": "/workspace/tmp/report.md"}, result=json.dumps(result))


STORED_SHOT = {"kind": "image", "mime_type": "image/png", "size": 2048, "url": "/dashboard/sessions/t1/tool-media/s1/"}


def screenshot(
    call_id: str,
    *,
    show_user: bool | str | int | None = None,
    media: tuple[dict, ...] = (STORED_SHOT,),
    status: str = "done",
    result: str = "",
) -> dict[str, Any]:
    args = {} if show_user is None else {"showUser": show_user}
    return tool_call(call_id, "browser_screenshot", args, result=result, status=status) | {"media": list(media)}


def delegate(
    call_id: str = "d1", *, args: dict | None = None, result: dict | str | None = None, legs: list | None = None
) -> dict[str, Any]:
    args = args or {"goal": "Fix lint", "targets": [{"repo_id": "a/x", "ref": "main", "prompt": "Fix lint in x"}]}
    if result is None:
        result = {"batch_id": "b1", "started": [started_leg()], "failed": []}
    seg = tool_call(call_id, "delegate_jobs", args, result=result if isinstance(result, str) else json.dumps(result))
    if legs is not None:
        seg["legs"] = legs
    return seg


def started_leg(repo_id: str = "a/x", ref: str = "main", *, after_turn: bool = False) -> dict[str, Any]:
    return {
        "repo_id": repo_id,
        "ref": ref,
        "thread_id": f"t-{repo_id.replace('/', '-')}",
        "session_url": f"https://daiv.example/dashboard/sessions/t-{repo_id.replace('/', '-')}/",
        "starts_after_this_turn": after_turn,
    }


def enriched_leg(repo_id: str = "a/x", ref: str = "main", *, state: str = "running", **extra: str) -> dict[str, Any]:
    leg = {"repo_id": repo_id, "ref": ref, "state": state, "merge_request_url": "", "session_url": ""}
    return {**leg, **extra}


def refused_question(call_id: str) -> dict[str, Any]:
    return tool_call(call_id, "ask_user_question", {"questions": []}, result="error: ask alone", status="error")


def question(call_id: str) -> dict[str, Any]:
    args = {"questions": [{"header": "Approach", "question": "Which fix?", "options": [], "multi_select": False}]}
    return tool_call(call_id, "ask_user_question", args, result=QUESTION_DELIVERED)


def status_turn(status: str) -> dict[str, Any]:
    message = CANCELLED_BY_USER_MESSAGE if status == "aborted" else RUN_FAILED_MESSAGE
    return {"id": f"run-status-{status}", "role": "run_status", "status": status, "message": message}


def setup_step(step_id: str, state: str = "done", *, took: int | None = 2000, **values: Any) -> dict[str, Any]:
    """A step of ``SetupProgress.as_dict``; ``took`` is in milliseconds, ``None`` while it runs or waits."""
    started = None if state in ("pending", "skipped") else 1000
    ended = None if started is None or took is None else started + took
    return {"id": step_id, "state": state, "started_at": started, "ended_at": ended, **values}


def setup_listing(*steps: dict[str, Any], outcome: str | None = "ready", took: int = 9000) -> dict[str, Any]:
    return {"started_at": 1000, "ended_at": 1000 + took if outcome else None, "outcome": outcome, "steps": list(steps)}
