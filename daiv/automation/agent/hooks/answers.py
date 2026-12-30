from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, ClassVar

from plugins.manifest import SafeText

from automation.agent.hooks.replies import Stop

if TYPE_CHECKING:
    from plugins.hooks import PluginHook

    from automation.agent.hooks.tools import Rewrite, ToolCall

BLOCK = "block"
OUTPUT_MAX_BYTES = 64 * 1024


class HookFailedError(Exception):
    """A hook gave no usable answer. The message says why, without anything the hook printed."""


@dataclass(frozen=True)
class HookResult:
    """What a hook's answer comes to.

    Args:
        text: What it tells the agent, empty for nothing.
        stop: How it blocked the message or the call; ``None`` when it didn't.
        reason: Why, in the hook's own words, as far as it gave any.
        end_reason: Why it ended the turn, empty when it doesn't say; ``None`` when it didn't.
        rewrite: What it made of the call's input; ``None`` when it left it alone.
        objects: Whether it objected to the call's result.
        failed: Whether it failed, and its plugin wants the agent told.
        replacement: DAIV's text of what it put in place of the call's result; ``None`` when it left it alone.
    """

    text: str = ""
    stop: Stop | None = None
    reason: str = ""
    end_reason: str | None = None
    rewrite: Rewrite | None = None
    objects: bool = False
    failed: bool = False
    replacement: str | None = None

    @property
    def stops(self) -> tuple[tuple[Stop, str], ...]:
        """Each way in which it stops something, with the reason."""
        stops = () if self.stop is None else ((self.stop, self.reason),)
        return stops if self.end_reason is None else (*stops, (Stop.ENDED, self.end_reason))

    @property
    def outcome(self) -> str:
        """How the log names it."""
        if self.rewrite is not None:
            return Stop.BLOCKED.value if self.rewrite.args is None else "rewrote"
        if self.stop is not None:
            return Stop.BLOCKED.value
        if self.replacement is not None:
            return "replaced"
        if self.end_reason is not None:
            return Stop.ENDED.value
        return "text" if self.text or self.objects or self.failed else "none"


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
    PERMISSIONS: ClassVar[dict[Any, Stop | None]] = {
        None: None,
        "allow": None,
        "deny": Stop.BLOCKED,
        "defer": Stop.DEFERRED,
        "ask": Stop.ASKED,
    }
    OLDER_DECISIONS = (None, "approve", BLOCK)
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
        return HookResult(self._text(answer, hook), end_reason=self._end_reason(answer or {}))

    def tool_result(self, hook: PluginHook, call: ToolCall) -> HookResult:
        """What a ``PreToolUse`` ``hook`` makes of ``call``.

        Raises :class:`HookFailedError` when the hook failed.
        """
        self._check_complete()
        if self.exit_code == self.BLOCKING_EXIT_CODE:
            return self._blocked_call(hook)
        answer = self._answer(hook)
        if answer is None:
            if self._is_cut_json:
                raise HookFailedError("cut JSON")
            return HookResult()
        output = self._output(answer, hook.event)
        text = self._text(answer, hook)
        end_reason = self._end_reason(answer)
        stop, reason = self._decision(answer, output)
        if stop is not None:
            return HookResult(text, stop, reason, end_reason)
        new_input = output.get("updatedInput")
        if not isinstance(new_input, dict | None):
            raise HookFailedError("invalid JSON")
        rewrite = None if new_input is None else call.rewrite(new_input)
        return HookResult(text, end_reason=end_reason, rewrite=rewrite)

    def feedback(self, hook: PluginHook, call: ToolCall, response: Any) -> HookResult:
        """What a ``PostToolUse`` ``hook`` makes of ``response``, the result of ``call`` as the hook got it.

        Raises :class:`HookFailedError` when the hook failed.
        """
        self._check_complete()
        if self.exit_code == self.BLOCKING_EXIT_CODE:
            try:
                return self._feedback(self._json(self._printed) or {}, hook, call, response, objects=True)
            except HookFailedError:
                return HookResult(self._errors, objects=True)
        answer = self._answer(hook)
        if answer is None:
            if self._is_cut_json:
                raise HookFailedError("cut JSON")
            return HookResult()
        return self._feedback(answer, hook, call, response)

    def _feedback(
        self, answer: dict[str, Any], hook: PluginHook, call: ToolCall, response: Any, *, objects: bool = False
    ) -> HookResult:
        """What a hook's JSON makes of ``response``. With ``objects``, its exit code already objected to it."""
        decision, output = answer.get("decision"), self._output(answer, hook.event)
        if decision not in self.OLDER_DECISIONS:
            raise HookFailedError("invalid JSON")
        reason = self._words(answer.get("reason"))
        if objects:
            reason = (reason if decision == BLOCK else "") or self._errors or reason
        elif decision != BLOCK:
            reason = ""
        new_response = output.get("updatedToolOutput")
        if new_response is None and call.is_mcp:
            new_response = output.get("updatedMCPToolOutput")
        return HookResult(
            "\n\n".join(text for text in (reason, self._text(answer, hook)) if text),
            end_reason=self._end_reason(answer),
            objects=objects or decision == BLOCK,
            replacement=call.replacement(new_response, response),
        )

    def _blocked_call(self, hook: PluginHook) -> HookResult:
        """What exit code 2 makes of a call: it blocks whatever the JSON says, or when that isn't valid."""
        try:
            answer = self._json(self._printed) or {}
            text = self._text(answer, hook)
            stop, reason = self._decision(answer, self._output(answer, hook.event))
        except HookFailedError:
            return HookResult(stop=Stop.BLOCKED, reason=self._errors)
        reason = (reason if stop is Stop.BLOCKED else "") or self._errors or reason
        return HookResult(text, Stop.BLOCKED, reason, self._end_reason(answer))

    @classmethod
    def _end_reason(cls, answer: dict[str, Any]) -> str | None:
        """Why a hook's JSON ends the turn, empty when it doesn't say; ``None`` when it doesn't end it."""
        return cls._words(answer.get("stopReason")) if answer.get("continue") is False else None

    def _decision(self, answer: dict[str, Any], output: dict[str, Any]) -> tuple[Stop | None, str]:
        """How a hook's JSON blocks a call, and why; ``None`` when it lets the call go ahead."""
        decision, older = output.get("permissionDecision"), answer.get("decision")
        if decision not in list(self.PERMISSIONS) or older not in self.OLDER_DECISIONS:
            raise HookFailedError("invalid JSON")
        reason, older_reason = self._words(output.get("permissionDecisionReason")), self._words(answer.get("reason"))
        if older == BLOCK and self.PERMISSIONS[decision] is not Stop.BLOCKED:
            return Stop.BLOCKED, older_reason or reason
        return self.PERMISSIONS[decision], reason or older_reason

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
    def _errors(self) -> str:
        return self._words(self.stderr.decode(errors="replace"))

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
    def _output(answer: dict[str, Any], event: str) -> dict[str, Any]:
        """The fields of ``answer`` that belong to ``event``."""
        output = answer.get("hookSpecificOutput")
        if output is None:
            return {}
        if not isinstance(output, dict) or output.get("hookEventName") != event:
            raise HookFailedError("invalid JSON")
        return output

    @classmethod
    def _context(cls, answer: dict[str, Any], event: str) -> str:
        text = cls._output(answer, event).get("additionalContext")
        if not isinstance(text, str | None):
            raise HookFailedError("invalid JSON")
        return text or ""
