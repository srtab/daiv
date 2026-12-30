from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from plugins.manifest import SafeText

if TYPE_CHECKING:
    from plugins.hooks import PluginHook


class HookFailedError(Exception):
    """A hook gave no usable answer. The message says why, without anything the hook printed."""


@dataclass(frozen=True)
class HookAnswer:
    """What one hook of an event left behind.

    Args:
        exit_code: ``None`` when no complete answer arrived.
        timed_out: Whether it was stopped at its time limit.
        seconds: How long it ran.
        stdout: What it printed, as far as it was kept.
        stderr: What it printed as errors, as far as it was kept.
    """

    BLOCKING_EXIT_CODE = 2
    FIELDS = frozenset({
        "continue",
        "decision",
        "hookSpecificOutput",
        "reason",
        "stopReason",
        "suppressOutput",
        "systemMessage",
        "terminalSequence",
    })

    exit_code: int | None = None
    timed_out: bool = False
    seconds: float = 0
    stdout: bytes = b""
    stderr: bytes = b""

    def session_text(self, hook: PluginHook) -> str:
        """What a ``SessionStart`` ``hook`` tells the agent, empty for nothing.

        Raises :class:`HookFailedError` when the hook failed.
        """
        if self.exit_code is None:
            raise HookFailedError("no answer")
        if self.timed_out:
            raise HookFailedError("timed out")
        if self.exit_code == self.BLOCKING_EXIT_CODE:
            return ""
        printed = self.stdout.decode(errors="replace")
        answer = self._json(printed)
        if self.exit_code != 0 and (answer is None or hook.on_failure == "block"):
            raise HookFailedError(f"exit code {self.exit_code}")
        text = printed if answer is None else self._context(answer, hook.event)
        return SafeText.safe(text) if text.strip() else ""

    @classmethod
    def _json(cls, printed: str) -> dict[str, Any] | None:
        """The JSON object ``printed`` holds; ``None`` for plain text. As in Claude Code, that is text no braces wrap,
        or JSON line by line with no hook's answer among the lines."""
        printed = printed.strip()
        if not (printed.startswith("{") and printed.endswith("}")):
            return None
        try:
            return json.loads(printed)
        except ValueError, RecursionError:
            if cls._is_json_lines(printed):
                return None
            raise HookFailedError("invalid JSON") from None

    @classmethod
    def _is_json_lines(cls, printed: str) -> bool:
        try:
            lines = [json.loads(line) for line in printed.splitlines() if line.strip()]
        except ValueError, RecursionError:
            return False
        return not any(isinstance(line, dict) and cls.FIELDS & line.keys() for line in lines)

    @staticmethod
    def _context(answer: dict[str, Any], event: str) -> str:
        output = answer.get("hookSpecificOutput")
        if output is None:
            return ""
        if not isinstance(output, dict) or output.get("hookEventName") != event:
            raise HookFailedError("invalid JSON")
        text = output.get("additionalContext")
        if not isinstance(text, str | None):
            raise HookFailedError("invalid JSON")
        return text or ""
