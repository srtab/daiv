import json

import pytest
from plugins.hooks import POST_TOOL_USE, PRE_TOOL_USE, SESSION_START, USER_PROMPT_SUBMIT, PluginHook

from automation.agent.hooks.answers import OUTPUT_MAX_BYTES, HookAnswer, HookFailedError, HookResult
from automation.agent.hooks.replies import Stop
from automation.agent.hooks.tools import Rewrite
from tests.unit_tests.automation.agent.hooks.test_tools import MCP, call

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
        (HookAnswer(0, stdout=_json(**{"continue": False})), HookResult(end_reason="")),
        (HookAnswer(0, stdout=_json(**{"continue": True})), HookResult()),
        (
            HookAnswer(0, stdout=_prompt_context(**{"continue": False, "stopReason": "enough\x00"})),
            HookResult("context", end_reason="enough"),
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


NO_FILE = "No such file or directory"


@pytest.mark.parametrize(
    ("command", "error"),
    [
        ('python3 "$ROOT/check.py"', f"/usr/bin/python3.14: can't open file '/p/check.py': [Errno 2] {NO_FILE}\n"),
        ("sh $ROOT/check.sh", "sh: 0: cannot open /p/check.sh: No such file\n"),
        ("sh $ROOT/check.sh", "sh: 0: Can't open /p/check.sh\n"),
        ("sh $ROOT/check.sh", f"sh: can't open '/p/check.sh': {NO_FILE}\n"),
        ("perl $ROOT/check.pl", f'Can\'t open perl script "/p/check.pl": {NO_FILE}\n'),
        ("uv run $ROOT/check.py", f"error: Failed to spawn: `/p/check.py`\n  cause: {NO_FILE} (os error 2)\n"),
        ("uv run $ROOT/check.py", f"error: Failed to spawn: `/p/check.py`\n  Caused by: {NO_FILE} (os error 2)\n"),
    ],
    ids=["python", "dash", "older-dash", "busybox", "perl", "uv", "older-uv"],
)
def test_a_prompt_hook_whose_script_is_missing_failed(command, error):
    answer = HookAnswer(2, stdout=b" \n", stderr=error.encode())
    with pytest.raises(HookFailedError, match="^missing script$"):
        answer.prompt_result(PluginHook(USER_PROMPT_SUBMIT, command))


@pytest.mark.parametrize(
    "reason",
    [
        f"{NO_FILE}: notes.md",
        "Blocked: can't open check.py",
        f"Not allowed: python3: can't open file '/p/check.py': [Errno 2] {NO_FILE}",
        f"python3: can't open file '/p/other.py': [Errno 2] {NO_FILE}",
        f"python3: can't open file '/p/check.py': [Errno 2] {NO_FILE}\nNot allowed",
    ],
    ids=["another-file", "own-words", "quoted", "another-script", "more-lines"],
)
def test_a_reason_that_reads_like_a_missing_script_still_blocks(reason):
    answer = HookAnswer(2, stderr=reason.encode())
    assert answer.prompt_result(PluginHook(USER_PROMPT_SUBMIT, "python3 $ROOT/check.py")) == HookResult(
        stop=Stop.BLOCKED, reason=reason
    )


@pytest.mark.parametrize(
    ("result", "outcome"),
    [
        (HookResult(), "none"),
        (HookResult("text"), "text"),
        (HookResult(stop=Stop.BLOCKED), "blocked"),
        (HookResult(stop=Stop.FAILED), "blocked"),
        (HookResult(stop=Stop.ASKED), "blocked"),
        (HookResult("text", end_reason=""), "ended"),
        (HookResult("text", end_reason="", rewrite=Rewrite({})), "rewrote"),
        (HookResult(rewrite=Rewrite(why="why")), "blocked"),
        (HookResult(objects=True), "text"),
        (HookResult(failed=True), "text"),
        (HookResult("text", end_reason="", replacement=""), "replaced"),
    ],
)
def test_how_the_log_names_a_result(result, outcome):
    assert result.outcome == outcome


TOOL = PluginHook(PRE_TOOL_USE, "run")
STRICT_TOOL = PluginHook(PRE_TOOL_USE, "run", on_failure="block")
LS = call("bash", command="ls")


def _decided(decision: object = None, *, top: dict | None = None, **output: object) -> bytes:
    fields = {"hookEventName": PRE_TOOL_USE, "permissionDecision": decision, **output}
    return json.dumps({"hookSpecificOutput": fields, **(top or {})}).encode()


END = {"continue": False, "stopReason": "enough"}


@pytest.mark.parametrize(
    ("answer", "result"),
    [
        (HookAnswer(0), HookResult()),
        (HookAnswer(0, stdout=b"plain text"), HookResult()),
        (HookAnswer(0, stdout=_decided("allow", permissionDecisionReason="fine")), HookResult()),
        (HookAnswer(0, stdout=_decided("deny", permissionDecisionReason="no")), HookResult("", Stop.BLOCKED, "no")),
        (HookAnswer(1, stdout=_decided("deny")), HookResult(stop=Stop.BLOCKED)),
        (HookAnswer(0, stdout=_decided("ask", permissionDecisionReason="hm")), HookResult("", Stop.ASKED, "hm")),
        (HookAnswer(0, stdout=_decided("defer", updatedInput={"command": "x"})), HookResult(stop=Stop.DEFERRED)),
        (HookAnswer(0, stdout=_json(decision="block", reason="no")), HookResult("", Stop.BLOCKED, "no")),
        (HookAnswer(0, stdout=_json(decision="approve")), HookResult()),
        (
            HookAnswer(0, stdout=_decided("allow", top={"decision": "block", "reason": "no"})),
            HookResult("", Stop.BLOCKED, "no"),
        ),
        (HookAnswer(0, stdout=_decided(additionalContext="note")), HookResult("note")),
        (
            HookAnswer(0, stdout=_decided("deny", additionalContext="note", permissionDecisionReason="no", top=END)),
            HookResult("note", Stop.BLOCKED, "no", "enough"),
        ),
        (HookAnswer(0, stdout=_json(**END)), HookResult(end_reason="enough")),
        (HookAnswer(0, stdout=_decided(updatedInput={"command": "ls"})), HookResult()),
        (
            HookAnswer(0, stdout=_decided("allow", updatedInput={"command": "ls -a"}, top=END)),
            HookResult(end_reason="enough", rewrite=Rewrite({"command": "ls -a"})),
        ),
        (HookAnswer(2, stderr=b" why\n"), HookResult("", Stop.BLOCKED, "why")),
        (HookAnswer(2, stderr=b"sh: no such file"), HookResult("", Stop.BLOCKED, "sh: no such file")),
        (HookAnswer(2, stdout=_decided("allow"), stderr=b"why"), HookResult("", Stop.BLOCKED, "why")),
        (HookAnswer(2, stdout=_decided("ask"), stderr=b"why"), HookResult("", Stop.BLOCKED, "why")),
        (HookAnswer(2, stdout=b"{not json}", stderr=b"why"), HookResult("", Stop.BLOCKED, "why")),
        (HookAnswer(2, stdout=_decided("maybe"), stderr=b"why"), HookResult("", Stop.BLOCKED, "why")),
        (
            HookAnswer(2, stdout=_decided("deny", permissionDecisionReason="no", top=END), stderr=b"why"),
            HookResult("", Stop.BLOCKED, "no", "enough"),
        ),
    ],
)
def test_what_a_tool_hook_makes_of_a_call(answer, result):
    assert answer.tool_result(TOOL, LS) == result


@pytest.mark.parametrize(
    ("answer", "hook", "reason"),
    [
        (HookAnswer(), TOOL, "no answer"),
        (HookAnswer(2, timed_out=True), TOOL, "timed out"),
        (HookAnswer(1, stdout=b"plain"), TOOL, "exit code 1"),
        (HookAnswer(1, stdout=_decided("allow")), STRICT_TOOL, "exit code 1"),
        (HookAnswer(0, stdout=b"{not json}"), TOOL, "invalid JSON"),
        (HookAnswer(0, stdout=_decided("maybe")), TOOL, "invalid JSON"),
        (HookAnswer(0, stdout=_decided(["deny"])), TOOL, "invalid JSON"),
        (HookAnswer(0, stdout=_json(decision="deny")), TOOL, "invalid JSON"),
        (HookAnswer(0, stdout=_decided(updatedInput="ls")), TOOL, "invalid JSON"),
        (HookAnswer(0, stdout=_context()), TOOL, "invalid JSON"),
        (HookAnswer(0, stdout=_decided(additionalContext="x" * OUTPUT_MAX_BYTES)[:OUTPUT_MAX_BYTES]), TOOL, "cut JSON"),
    ],
)
def test_a_tool_hook_that_failed_says_why(answer, hook, reason):
    with pytest.raises(HookFailedError, match=f"^{reason}$"):
        answer.tool_result(hook, LS)


RESULT = PluginHook(POST_TOOL_USE, "run")
STRICT_RESULT = PluginHook(POST_TOOL_USE, "run", on_failure="block")
READ = call("ls", path="/a")
BLOCKS = {"decision": "block", "reason": "no"}


def _output(top: dict | None = None, **output: object) -> bytes:
    return json.dumps({"hookSpecificOutput": {"hookEventName": POST_TOOL_USE, **output}, **(top or {})}).encode()


@pytest.mark.parametrize(
    ("answer", "result"),
    [
        (HookAnswer(0), HookResult()),
        (HookAnswer(0, stdout=b"plain text"), HookResult()),
        (HookAnswer(0, stdout=_output(additionalContext="note")), HookResult("note")),
        (HookAnswer(0, stdout=_json(**BLOCKS)), HookResult("no", objects=True)),
        (HookAnswer(0, stdout=_json(decision="block")), HookResult(objects=True)),
        (HookAnswer(0, stdout=_json(reason="no")), HookResult()),
        (HookAnswer(0, stdout=_output(BLOCKS, additionalContext="note")), HookResult("no\n\nnote", objects=True)),
        (HookAnswer(0, stdout=_json(**END)), HookResult(end_reason="enough")),
        (
            HookAnswer(0, stdout=_output(BLOCKS | END, updatedToolOutput="new", additionalContext="note")),
            HookResult("no\n\nnote", end_reason="enough", objects=True, replacement="new"),
        ),
        (HookAnswer(0, stdout=_output(updatedToolOutput="")), HookResult(replacement="")),
        (HookAnswer(0, stdout=_output(updatedToolOutput=None)), HookResult()),
        (HookAnswer(0, stdout=_output(updatedToolOutput="own")), HookResult()),
        (HookAnswer(0, stdout=_output(updatedMCPToolOutput="new")), HookResult()),
        (HookAnswer(1, stdout=_output(updatedToolOutput="new")), HookResult(replacement="new")),
        (HookAnswer(2), HookResult(objects=True)),
        (HookAnswer(2, stderr=b" why\n"), HookResult("why", objects=True)),
        (HookAnswer(2, stderr=b"why", stdout=b"{not json}"), HookResult("why", objects=True)),
        (HookAnswer(2, stderr=b"why", stdout=_json(decision="maybe")), HookResult("why", objects=True)),
        (HookAnswer(2, stderr=b"why", stdout=_json(**BLOCKS)), HookResult("no", objects=True)),
        (HookAnswer(2, stderr=b"why", stdout=_json(reason="other")), HookResult("why", objects=True)),
        (
            HookAnswer(2, stderr=b"why", stdout=_output(END, updatedToolOutput="new", additionalContext="note")),
            HookResult("why\n\nnote", end_reason="enough", objects=True, replacement="new"),
        ),
    ],
)
def test_what_a_hook_makes_of_a_result(answer, result):
    assert answer.feedback(RESULT, READ, "own") == result


@pytest.mark.parametrize(
    ("output", "replacement"),
    [
        ({"updatedMCPToolOutput": "second"}, "second"),
        ({"updatedToolOutput": "first", "updatedMCPToolOutput": "second"}, "first"),
        ({"updatedToolOutput": None, "updatedMCPToolOutput": [{"type": "text", "text": "second"}]}, "second"),
    ],
)
def test_an_mcp_tools_result_has_a_field_of_its_own(output, replacement):
    assert HookAnswer(0, stdout=_output(**output)).feedback(RESULT, MCP, "own").replacement == replacement


@pytest.mark.parametrize(
    ("answer", "hook", "reason"),
    [
        (HookAnswer(), RESULT, "no answer"),
        (HookAnswer(2, timed_out=True), RESULT, "timed out"),
        (HookAnswer(1, stdout=b"plain"), RESULT, "exit code 1"),
        (HookAnswer(1, stdout=_output(updatedToolOutput="new")), STRICT_RESULT, "exit code 1"),
        (HookAnswer(0, stdout=b"{not json}"), RESULT, "invalid JSON"),
        (HookAnswer(0, stdout=_json(decision="maybe")), RESULT, "invalid JSON"),
        (HookAnswer(0, stdout=_decided()), RESULT, "invalid JSON"),
        (HookAnswer(0, stdout=_output(additionalContext=1)), RESULT, "invalid JSON"),
        (
            HookAnswer(0, stdout=_output(updatedToolOutput="x" * OUTPUT_MAX_BYTES)[:OUTPUT_MAX_BYTES]),
            RESULT,
            "cut JSON",
        ),
    ],
)
def test_a_hook_that_failed_on_a_result_says_why(answer, hook, reason):
    with pytest.raises(HookFailedError, match=f"^{reason}$"):
        answer.feedback(hook, READ, "own")
