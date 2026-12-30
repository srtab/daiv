from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from plugins.manifest import SafeText

from automation.agent.hooks.replies import Stop

if TYPE_CHECKING:
    from plugins.hooks import PluginHook

BLOCK = "block"
OUTPUT_MAX_BYTES = 64 * 1024


class HookFailedError(Exception):
    """A hook gave no usable answer. The message says why, without anything the hook printed."""


@dataclass(frozen=True)
class HookResult:
    """What a hook's answer comes to.

    Args:
        text: What it tells the agent, empty for nothing.
        stop: Why the message goes no further; ``None`` when it goes on.
        reason: Why, in the hook's own words, as far as it gave any.
    """

    text: str = ""
    stop: Stop | None = None
    reason: str = ""

    @property
    def outcome(self) -> str:
        """How the log names it."""
        if self.stop is not None:
            return Stop.BLOCKED.value if self.stop.is_block else self.stop.value
        return "text" if self.text else "none"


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
    MISSING_SCRIPT = tuple(
        re.compile(error, re.IGNORECASE)
        for error in (
            r"""(?:\S*/)?python[\d.]*: can't open file '([^'\n]+)'(?:: .*)?""",
            r"""(?:\S*/)?(?:da|a)?sh: (?:0: )?can(?:'t|not) open '?([^':\n]+)'?(?:: .*)?""",
            r"""can't open perl script "([^"\n]+)": .*""",
            r"""error: failed to spawn: `([^`\n]+)`\n\s*(?:cause|caused by): no such file.*""",
        )
    )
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
        self._check_complete()
        if self.exit_code == self.BLOCKING_EXIT_CODE:
            return ""
        return self._text(self._answer(hook), hook)

    def prompt_result(self, hook: PluginHook) -> HookResult:
        """What a ``UserPromptSubmit`` ``hook`` makes of the message.

        Raises :class:`HookFailedError` when the hook failed.
        """
        self._check_complete()
        if self.exit_code == self.BLOCKING_EXIT_CODE:
            return HookResult(stop=Stop.BLOCKED, reason=self._blocking_reason(hook))
        answer = self._answer(hook)
        if answer is None and self._is_cut_json:
            raise HookFailedError("cut JSON")
        if answer is not None and answer.get("decision") == BLOCK:
            return HookResult(stop=Stop.BLOCKED, reason=self._words(answer.get("reason")))
        text = self._text(answer, hook)
        if answer is not None and answer.get("continue") is False:
            return HookResult(text, Stop.ENDED, self._words(answer.get("stopReason")))
        return HookResult(text)

    def _check_complete(self) -> None:
        if self.exit_code is None:
            raise HookFailedError("no answer")
        if self.timed_out:
            raise HookFailedError("timed out")

    def _answer(self, hook: PluginHook) -> dict[str, Any] | None:
        """The hook's JSON; ``None`` for plain text."""
        answer = self._json(self._printed)
        if self.exit_code != 0 and (answer is None or hook.blocks_on_failure):
            raise HookFailedError(f"exit code {self.exit_code}")
        return answer

    def _text(self, answer: dict[str, Any] | None, hook: PluginHook) -> str:
        text = self._printed if answer is None else self._context(answer, hook.event)
        return SafeText.safe(text) if text.strip() else ""

    @property
    def _printed(self) -> str:
        return self.stdout.decode(errors="replace")

    @property
    def _is_cut_json(self) -> bool:
        """Whether it printed a JSON object longer than DAIV reads, whose decision is then unknown."""
        printed = self._printed.strip()
        return len(self.stdout) >= OUTPUT_MAX_BYTES and printed.startswith("{") and not printed.endswith("}")

    def _blocking_reason(self, hook: PluginHook) -> str:
        """Why the hook ended with exit code 2, which an interpreter also does when it can't open the hook's script."""
        errors = self.stderr.decode(errors="replace")
        if not self._printed.strip() and self._names_missing_script(errors, hook):
            raise HookFailedError("missing script")
        try:
            answer = self._json(self._printed) or {}
        except HookFailedError:
            answer = {}
        reason = self._words(answer.get("reason"))
        if reason and answer.get("decision") == BLOCK:
            return reason
        return self._words(errors) or reason

    @classmethod
    def _names_missing_script(cls, errors: str, hook: PluginHook) -> bool:
        """Whether ``errors`` is only an interpreter's own error about a script that ``hook``'s command names. A hook's
        reason can quote the same words, from the message for instance, and still blocks."""
        found = (error.fullmatch(errors.strip()) for error in cls.MISSING_SCRIPT)
        return any(match and PurePosixPath(match[1]).name in hook.shown_command for match in found)

    @staticmethod
    def _words(value: Any) -> str:
        return SafeText.safe(value).strip() if isinstance(value, str) else ""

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
