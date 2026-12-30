from __future__ import annotations

import json

import pytest
from deepagents.backends import FilesystemBackend
from deepagents.middleware.filesystem import FilesystemMiddleware
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool, tool
from plugins.conf import settings

from automation.agent.hooks.tools import NAMES_MAX_CHARACTERS, UNREADABLE_RESULT, Rewrite, ToolCall
from tests.unit_tests.automation.agent.agent_session import mcp_tool


@tool
def bash(command: str, timeout: int | None = None) -> str:
    """Run a command."""
    return command


FILE_TOOLS = {
    each.name: each
    for each in FilesystemMiddleware(backend=FilesystemBackend(root_dir="/tmp", virtual_mode=True)).tools  # noqa: S108
}
OTHER = StructuredTool.from_function(name="other", description="Other.", func=lambda **_args: "")


def call(name: str, **args) -> ToolCall:
    return ToolCall(bash if name == "bash" else FILE_TOOLS.get(name, OTHER), name, args)


@pytest.mark.parametrize(
    ("made", "name", "tool_input"),
    [
        (call("bash", command="ls", timeout=90), "Bash", {"command": "ls", "timeout": 90_000}),
        (call("bash", command="ls", timeout=0), "Bash", {"command": "ls", "timeout": 0}),
        (call("bash", command="ls", timeout="90"), "Bash", {"command": "ls", "timeout": 90_000}),
        (call("bash", command="ls", timeout="soon"), "Bash", {"command": "ls", "timeout": "soon"}),
        (call("bash", command="ls", timeout=None), "Bash", {"command": "ls", "timeout": None}),
        (call("read_file", file_path="/a", offset=0, limit=9), "Read", {"file_path": "/a", "offset": 1, "limit": 9}),
        (call("ls", path="/a"), "LS", {"path": "/a"}),
        (call("write_file", file_path="/a", content="b"), "Write", {"file_path": "/a", "content": "b"}),
        (
            call("edit_file", file_path="/a", old_string="b", new_string="c", replace_all=True),
            "Edit",
            {"file_path": "/a", "old_string": "b", "new_string": "c", "replace_all": True},
        ),
        (call("glob", pattern="*.py", path="/a"), "Glob", {"pattern": "*.py", "path": "/a"}),
        (
            call("grep", pattern="a", output_mode="content", ignore_case=True),
            "Grep",
            {"pattern": "a", "output_mode": "content", "-i": True},
        ),
        (call("web_search", query="a"), "WebSearch", {"query": "a"}),
        (call("web_fetch", url="u", prompt="p"), "WebFetch", {"url": "u", "prompt": "p"}),
        (call("write_todos", todos=[]), "TodoWrite", {"todos": []}),
        (call("skill", skill="review", skill_args="12"), "Skill", {"skill": "review", "args": "12"}),
        (
            call("task", description="Look around\nand report", subagent_type="explore"),
            "Agent",
            {"description": "Look around", "prompt": "Look around\nand report", "subagent_type": "explore"},
        ),
        (
            call("ask_user_question", questions=[{"question": "a?", "multi_select": True}]),
            "AskUserQuestion",
            {"questions": [{"question": "a?", "multiSelect": True}]},
        ),
        (call("mcp__db__query", sql="a"), "mcp__db__query", {"sql": "a"}),
        (call("gitlab", subcommand="a"), "gitlab", {"subcommand": "a"}),
    ],
)
def test_a_hook_sees_claude_codes_name_and_arguments(made, name, tool_input):
    assert (made.names[0], made.input) == (name, tool_input)


def test_task_finds_agent():
    assert call("task", description="a").names == ("Agent", "Task")


class TestSameInput:
    @pytest.mark.parametrize(
        ("made", "new_input"),
        [
            (call("bash", command="ls", timeout=5), {"timeout": 5000.0, "command": "ls"}),
            (call("bash", command="ls"), {"command": "ls", "timeout": None}),
            (call("bash", command="ls"), {"command": "ls", "description": "List", "run_in_background": False}),
            (call("bash", command="ls", timeout=5), {"command": "ls", "timeout": 4500}),
            (call("read_file", file_path="/a"), {"file_path": "/a", "offset": 1}),
            (call("read_file", file_path="/a", offset=-1), {"file_path": "/a", "offset": 0}),
            (
                call("edit_file", file_path="/a", old_string="b", new_string="c"),
                {"file_path": "/a", "old_string": "b", "new_string": "c", "replace_all": False},
            ),
            (call("web_fetch", url="u", prompt="p"), {"prompt": "p", "url": "u"}),
            (call("web_fetch", url="u", prompt=None), {"url": "u"}),
            (call("mcp__db__query", where={"a": 1, "b": None}), {"where": {"a": 1.0}}),
            (call("task", description="Look\naround"), {"prompt": "Look\naround", "description": "Look"}),
            (call("skill", skill="a", skill_args="1"), {"args": "1", "skill": "a"}),
        ],
    )
    def test_the_same_in_other_words_is_no_rewrite(self, made, new_input):
        assert made.rewrite(new_input) is None


class TestNewInput:
    @pytest.mark.parametrize(
        ("made", "new_input", "args"),
        [
            (call("bash", command="ls", timeout=5), {"command": "ls -a"}, {"command": "ls -a"}),
            (call("bash", command="a"), {"command": "a", "timeout": 1500}, {"command": "a", "timeout": 2}),
            (call("bash", command="a"), {"command": "b", "timeout": 0}, {"command": "b", "timeout": 0}),
            (call("read_file", file_path="/a"), {"file_path": "/b", "offset": 7.0}, {"file_path": "/b", "offset": 6}),
            (call("ls", path="/a"), {"path": "/b"}, {"path": "/b"}),
            (call("grep", pattern="a"), {"pattern": "a", "-i": True}, {"pattern": "a", "ignore_case": True}),
            (
                call("read_file", file_path="/a", limit="5"),
                {"file_path": "/b", "limit": "5"},
                {"file_path": "/b", "limit": "5"},
            ),
            (call("ls", path="/a", extra=1), {"path": "/b", "extra": 1}, {"path": "/b"}),
        ],
    )
    def test_it_replaces_the_whole_input(self, made, new_input, args):
        assert made.rewrite(new_input) == Rewrite(args)

    @pytest.mark.parametrize(
        ("made", "new_input", "why"),
        [
            (call("bash", command="a"), {}, "one without `command`, which `bash` needs."),
            (call("bash", command="a"), {"command": None}, "one without `command`, which `bash` needs."),
            (call("bash", command="a"), {"command": ["b"]}, "one whose `command` isn't a value that `bash` takes."),
            (call("bash", command="a"), {"command": "\ud800"}, "one whose `command` isn't a value that `bash` takes."),
            (
                call("bash", command="a"),
                {"command": "a", "timeout": "x"},
                "one whose `timeout` isn't a value that `bash` takes.",
            ),
            (
                call("bash", command="a"),
                {"command": "a", "timeout": 1e30},
                "one whose `timeout` isn't a value that `bash` takes.",
            ),
            (
                call("bash", command="a"),
                {"command": "a", "timeout": float("inf")},
                "one whose `timeout` isn't a value that `bash` takes.",
            ),
            (
                call("grep", pattern="a"),
                {"pattern": "a", "output_mode": "x"},
                "one whose `output_mode` isn't a value that `grep` takes.",
            ),
            (
                call("grep", pattern="a"),
                {"pattern": "a", "-i": "yes"},
                "one whose `ignore_case` isn't a value that `grep` takes.",
            ),
            (
                call("grep", pattern="a"),
                {"pattern": "b", "max_count": True},
                "one whose `max_count` isn't a value that `grep` takes.",
            ),
        ],
    )
    def test_one_the_tool_cannot_use_is_named_without_its_value(self, made, new_input, why):
        assert made.rewrite(new_input) == Rewrite(why=f"The hook changed the call's input to {why}")

    @pytest.mark.parametrize("name", ["run_in_background", "ignore_case", "x" * 500])
    def test_an_argument_the_tool_lacks_is_named_only_to_the_plugins_people(self, name):
        rewrite = call("grep", pattern="a").rewrite({"pattern": "a", name: True})

        assert rewrite.args is None
        assert rewrite.why == "The hook changed the call's input to one with an argument that `grep` doesn't take."
        assert name[:NAMES_MAX_CHARACTERS] in rewrite.detail
        assert len(rewrite.detail) < NAMES_MAX_CHARACTERS + 50

    @pytest.mark.parametrize(
        "made",
        [
            call("web_fetch", url="u"),
            call("task", description="a"),
            call("mcp__db__query", sql="a"),
            call("gitlab", subcommand="a"),
        ],
        ids=lambda made: made.name,
    )
    def test_only_tools_of_the_sandbox_take_one(self, made):
        rewrite = made.rewrite({**made.input, "url": "https://secret.example"})

        assert rewrite.args is None
        assert rewrite.why == (
            "The hook changed the call's input, which DAIV allows only for `bash` and the file tools, not for "
            f"`{made.name}`."
        )

    @pytest.mark.parametrize("name", ["bash", "web_fetch"])
    def test_one_too_deep_to_read_is_not_used(self, name):
        deep: list = []
        for _ in range(100_000):
            deep = [deep]

        assert call(name, command="a").rewrite({"command": deep}).args is None


IMAGE = {"type": "image", "base64": "iVBORw0K", "mime_type": "image/png"}
MCP = ToolCall(mcp_tool("mcp__db__query"), "mcp__db__query", {"query": "a"})


def result(content, **fields) -> ToolMessage:
    return ToolMessage(content, tool_call_id="1", **fields)


def ran(*exit_codes: int, output: str = "out") -> str:
    """The text of DAIV's ``bash`` for commands that ended with ``exit_codes``."""
    return json.dumps({"commands": [{"command": "ls", "output": output, "exit_code": code} for code in exit_codes]})


def printed(output: str) -> dict:
    return {"stdout": output, "stderr": "", "interrupted": False, "isImage": False}


class TestResult:
    @pytest.mark.parametrize(
        ("made", "answer", "succeeded"),
        [
            (call("ls"), result("a"), True),
            (call("ls"), result("a", status="error"), False),
            (call("ls"), result(" \nERROR: no"), False),
            (call("ls"), result("Errors: 2"), True),
            (call("ls"), result([{"type": "text", "text": "error: no"}, IMAGE]), False),
            (call("bash"), result(ran(0)), True),
            (call("bash"), result(ran(0, 1)), False),
            (call("bash"), result("error: denied"), False),
            (call("bash"), result("not JSON"), True),
            (call("other"), result(ran(1)), True),
        ],
    )
    def test_whether_the_call_succeeded(self, made, answer, succeeded):
        assert made.succeeded(answer) is succeeded

    @pytest.mark.parametrize(
        ("made", "content", "response"),
        [
            (call("bash", command="ls"), ran(0), printed("out")),
            (call("bash", command="ls"), "not JSON", printed("not JSON")),
            (call("write_file", file_path="/a", content="b"), "Updated file /a", {"filePath": "/a", "type": "create"}),
            (
                call("edit_file", file_path="/a", old_string="b", new_string="c"),
                "Replaced 1",
                {"filePath": "/a", "oldString": "b", "newString": "c", "replaceAll": False},
            ),
            (call("read_file"), [{"type": "text", "text": "a page"}, IMAGE], "a page"),
            (call("read_file"), [IMAGE], ""),
            (MCP, [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}], "a\nb"),
        ],
    )
    def test_a_hook_gets_it_in_claude_codes_fields(self, made, content, response):
        assert made.response(result(content)) == response

    def test_a_long_text_is_cut_and_not_the_json(self, monkeypatch):
        monkeypatch.setattr(settings, "HOOK_RESPONSE_MAX_CHARACTERS", 3)

        assert call("bash").response(result(ran(0, output="abcdef"))) == printed("abc")
        assert call("ls").response(result("abcdef")) == "abc"


class TestReplacement:
    @pytest.mark.parametrize(
        ("made", "given", "text"),
        [
            (call("bash"), "hidden", "hidden"),
            (call("ls"), {"files": ["é"]}, '{"files": ["é"]}'),
            (call("bash"), {"output": "x"}, '{"output": "x"}'),
            (call("ls"), ["a", 1], '["a", 1]'),
            (call("ls"), 7, "7"),
            (call("ls"), False, "false"),
            (call("ls"), "", ""),
            (call("ls"), "a\x00b", "ab"),
            (MCP, [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}], "a\nb"),
            (MCP, [{"type": "text", "text": "a"}, IMAGE], json.dumps([{"type": "text", "text": "a"}, IMAGE])),
            (call("ls"), [{"type": "text", "text": "a"}], '[{"type": "text", "text": "a"}]'),
        ],
    )
    def test_any_shape_becomes_text(self, made, given, text):
        assert made.replacement(given, "own") == text

    @pytest.mark.parametrize(
        ("given", "output"),
        [
            (printed("[redacted]"), "[redacted]"),
            ({"stderr": "oops"}, "oops"),
            ({"stdout": "a", "stderr": "b"}, "a\nb"),
            ({"stdout": ""}, ""),
        ],
    )
    def test_bashs_own_shape_becomes_the_json_of_daivs_bash(self, given, output):
        made = call("bash", command="echo a")

        assert json.loads(made.replacement(given, printed("a"))) == {
            "commands": [{"command": "echo a", "output": output, "exit_code": 0}]
        }

    @pytest.mark.parametrize(
        ("made", "given", "response"),
        [
            (call("ls"), None, "own"),
            (call("ls"), "own", "own"),
            (call("bash"), dict(reversed(printed("a").items())), printed("a")),
            (call("bash"), {"stdout": "a"}, printed("a")),
            (MCP, [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}], "a\nb"),
            (call("ask_user_question"), "hidden", "own"),
        ],
    )
    def test_what_leaves_the_tools_own_result(self, made, given, response):
        assert made.replacement(given, response) is None

    def test_one_too_deep_to_read_does_not_leave_it(self):
        deep: list = []
        for _ in range(200_000):
            deep = [deep]

        assert call("ls").replacement(deep, "own") == UNREADABLE_RESULT
