import json

import pytest
from plugins.hooks import SESSION_START, USER_PROMPT_SUBMIT, PluginHook

from automation.agent.hooks.answers import OUTPUT_MAX_BYTES, HookAnswer, HookFailedError, HookResult
from automation.agent.hooks.replies import Stop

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


PROMPT = PluginHook(USER_PROMPT_SUBMIT, "run")
STRICT_PROMPT = PluginHook(USER_PROMPT_SUBMIT, "run", on_failure="block")


def _json(**fields: object) -> bytes:
    return json.dumps(fields).encode()


def _prompt_context(**fields: object) -> bytes:
    output = {"hookEventName": USER_PROMPT_SUBMIT, "additionalContext": "context"}
    return _json(hookSpecificOutput=output, **fields)


@pytest.mark.parametrize("hook", [PROMPT, STRICT_PROMPT])
@pytest.mark.parametrize(
    ("answer", "result"),
    [
        (HookAnswer(0, stdout=b"plain"), HookResult("plain")),
        (HookAnswer(0, stdout=b" \n"), HookResult()),
        (HookAnswer(0, stdout=_prompt_context()), HookResult("context")),
        (HookAnswer(2, stderr=b"why\n", stdout=_json(reason="other")), HookResult(stop=Stop.BLOCKED, reason="why")),
        (HookAnswer(2, stdout=_json(reason="why")), HookResult(stop=Stop.BLOCKED, reason="why")),
        (
            HookAnswer(2, stderr=b"noise", stdout=_json(decision="block", reason="why")),
            HookResult(stop=Stop.BLOCKED, reason="why"),
        ),
        (HookAnswer(2, stderr=b"why", stdout=_json(decision="block")), HookResult(stop=Stop.BLOCKED, reason="why")),
        (HookAnswer(2, stderr=b"why", stdout=b"{not json}"), HookResult(stop=Stop.BLOCKED, reason="why")),
        (HookAnswer(2, stdout=b"{not json}"), HookResult(stop=Stop.BLOCKED)),
        (HookAnswer(2), HookResult(stop=Stop.BLOCKED)),
        (HookAnswer(2, stdout=b"x", stderr=b"No such file"), HookResult(stop=Stop.BLOCKED, reason="No such file")),
        (HookAnswer(0, stdout=_prompt_context(decision="block", reason="why")), HookResult("", Stop.BLOCKED, "why")),
        (HookAnswer(0, stdout=_json(decision="block", reason=["why"])), HookResult(stop=Stop.BLOCKED)),
        (HookAnswer(0, stdout=_json(decision="approve")), HookResult()),
        (HookAnswer(0, stdout=_json(**{"continue": False})), HookResult(stop=Stop.ENDED)),
        (HookAnswer(0, stdout=_json(**{"continue": True})), HookResult()),
        (
            HookAnswer(0, stdout=_prompt_context(**{"continue": False, "stopReason": "enough\x00"})),
            HookResult("context", Stop.ENDED, "enough"),
        ),
        (
            HookAnswer(0, stdout=_json(**{"continue": False, "stopReason": "b", "decision": "block", "reason": "a"})),
            HookResult("", Stop.BLOCKED, "a"),
        ),
    ],
)
def test_what_a_prompt_hook_makes_of_a_message(answer, hook, result):
    assert answer.prompt_result(hook) == result


@pytest.mark.parametrize(
    ("answer", "hook", "reason"),
    [
        (HookAnswer(), PROMPT, "no answer"),
        (HookAnswer(2, timed_out=True), PROMPT, "timed out"),
        (HookAnswer(1, stdout=b"plain"), PROMPT, "exit code 1"),
        (HookAnswer(1, stdout=_json(decision="block")), STRICT_PROMPT, "exit code 1"),
        (HookAnswer(0, stdout=b"{not json}"), PROMPT, "invalid JSON"),
        (HookAnswer(2, stderr=b"python3: can't open file '/x/check.py'"), PROMPT, "missing script"),
        (HookAnswer(2, stdout=b" \n", stderr=b"sh: 0: CAN'T OPEN /x/check.sh"), PROMPT, "missing script"),
        (HookAnswer(2, stderr=b"[Errno 2] No Such File or directory"), PROMPT, "missing script"),
        (
            HookAnswer(0, stdout=_json(decision="block", reason="x" * OUTPUT_MAX_BYTES)[:OUTPUT_MAX_BYTES]),
            PROMPT,
            "cut JSON",
        ),
    ],
)
def test_a_prompt_hook_that_failed_says_why(answer, hook, reason):
    with pytest.raises(HookFailedError, match=f"^{reason}$"):
        answer.prompt_result(hook)


@pytest.mark.parametrize(
    ("result", "outcome"),
    [
        (HookResult(), "none"),
        (HookResult("text"), "text"),
        (HookResult(stop=Stop.BLOCKED), "blocked"),
        (HookResult(stop=Stop.FAILED), "blocked"),
        (HookResult("text", Stop.ENDED), "ended"),
    ],
)
def test_how_the_log_names_a_result(result, outcome):
    assert result.outcome == outcome
