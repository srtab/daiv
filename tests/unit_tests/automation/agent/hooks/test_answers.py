import json

import pytest
from plugins.hooks import SESSION_START, PluginHook

from automation.agent.hooks.answers import HookAnswer, HookFailedError

HOOK = PluginHook(SESSION_START, "run")
STRICT = PluginHook(SESSION_START, "run", on_failure="block")


def _context(text: object = "context", event: str = SESSION_START) -> bytes:
    return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}).encode()


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (HookAnswer(0, stdout=b"plain\n"), "plain\n"),
        (HookAnswer(0, stdout=b" \n"), ""),
        (HookAnswer(0, stdout=b"a\x00b\xff"), "ab\ufffd"),
        (HookAnswer(0, stdout=b" " + _context()), "context"),
        (HookAnswer(0, stdout=b"{braces} first"), "{braces} first"),
        (HookAnswer(0, stdout=b'{"a": 1}\n{"b": 2}'), '{"a": 1}\n{"b": 2}'),
        (HookAnswer(0, stdout=b'{"systemMessage": "for people"}'), ""),
        (HookAnswer(0, stdout=b'["a list"]'), '["a list"]'),
        (HookAnswer(1, stdout=_context()), "context"),
        (HookAnswer(2, stdout=b"plain", stderr=b"why"), ""),
    ],
)
def test_what_a_hook_tells_the_agent(answer, text):
    assert answer.session_text(HOOK) == text


@pytest.mark.parametrize(
    ("answer", "hook", "reason"),
    [
        (HookAnswer(), HOOK, "no answer"),
        (HookAnswer(2, timed_out=True), HOOK, "timed out"),
        (HookAnswer(1, stdout=b"plain"), HOOK, "exit code 1"),
        (HookAnswer(1, stdout=_context()), STRICT, "exit code 1"),
        (HookAnswer(0, stdout=b"{not json}"), HOOK, "invalid JSON"),
        (HookAnswer(0, stdout=b'{"a": ' * 100_000 + b"}"), HOOK, "invalid JSON"),
        (HookAnswer(0, stdout=b'{"a": 1}\n' + _context()), HOOK, "invalid JSON"),
        (HookAnswer(0, stdout=b'{"hookSpecificOutput": {"additionalContext": "context"}}'), HOOK, "invalid JSON"),
        (HookAnswer(0, stdout=_context(["a"])), HOOK, "invalid JSON"),
        (HookAnswer(0, stdout=_context(event="PreToolUse")), HOOK, "invalid JSON"),
        (HookAnswer(0, stdout=b'{"hookSpecificOutput": "x"}'), HOOK, "invalid JSON"),
    ],
)
def test_a_hook_that_failed_says_why(answer, hook, reason):
    with pytest.raises(HookFailedError, match=f"^{reason}$"):
        answer.session_text(hook)
