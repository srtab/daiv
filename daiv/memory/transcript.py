from __future__ import annotations

from typing import Any

from automation.agent.memory_marks import is_left_out_of_memory, names_skill
from automation.agent.synthetic import ISSUE_CONTEXT_KIND, synthetic_kind
from automation.agent.utils import extract_text_content

MAX_TOOL_OUTPUT_CHARS = 1_000
MAX_TOOL_ARG_CHARS = 200
MAX_ISSUE_CHARS = 2_000
MAX_TRANSCRIPT_CHARS = 60_000


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"... [truncated {len(text) - limit} chars]"


def _skill_call_ids(messages: list[Any]) -> set[str]:
    """The calls that ran a skill or whose result holds one's text."""
    marked = {
        message.tool_call_id
        for message in messages
        if getattr(message, "type", None) == "tool" and is_left_out_of_memory(message)
    }
    calls = (call for message in messages for call in getattr(message, "tool_calls", None) or [])
    return marked | {call["id"] for call in calls if names_skill(call)}


def serialize_transcript(messages: list[Any], *, max_chars: int = MAX_TRANSCRIPT_CHARS) -> str:
    """Serialize a LangGraph message list into a compact plain-text transcript.

    Keeps roles, text content, tool names and truncated args/outputs. Of DAIV's synthetic messages
    only the issue a run started from is kept, truncated; the harness's reminders are left out, and so are skill calls,
    skill text and the replies of slash commands, which hold what is in a person's own skills. When the
    result exceeds ``max_chars``, the middle is elided: the head holds the task definition and the tail
    holds outcomes/corrections — where extraction signal lives.
    """
    lines: list[str] = []
    skill_calls = _skill_call_ids(messages)
    for message in messages:
        kind = synthetic_kind(message)
        if kind == ISSUE_CONTEXT_KIND:
            lines.append(f"[issue] {_truncate(extract_text_content(message.content), MAX_ISSUE_CHARS)}")
            continue
        if kind is not None:
            continue
        msg_type = getattr(message, "type", "unknown")
        if is_left_out_of_memory(message) or getattr(message, "tool_call_id", None) in skill_calls:
            continue
        if msg_type == "tool":
            name = getattr(message, "name", None) or "tool"
            content = _truncate(extract_text_content(message.content), MAX_TOOL_OUTPUT_CHARS)
            lines.append(f"[tool:{name}] {content}")
            continue
        if text := extract_text_content(message.content):
            lines.append(f"[{msg_type}] {text}")
        for tool_call in getattr(message, "tool_calls", None) or []:
            if tool_call.get("id") in skill_calls:
                continue
            args = _truncate(str(tool_call.get("args", {})), MAX_TOOL_ARG_CHARS)
            lines.append(f"[{msg_type}:tool_call] {tool_call.get('name', '?')}({args})")

    transcript = "\n".join(lines)
    if len(transcript) <= max_chars:
        return transcript
    head_chars = max_chars // 3
    return transcript[:head_chars] + "\n... [transcript middle elided] ...\n" + transcript[-(max_chars - head_chars) :]
