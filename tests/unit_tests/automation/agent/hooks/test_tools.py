from __future__ import annotations

import pytest
from deepagents.backends import FilesystemBackend
from deepagents.middleware.filesystem import FilesystemMiddleware
from langchain_core.tools import StructuredTool, tool

from automation.agent.hooks.tools import NAMES_MAX_CHARACTERS, Rewrite, ToolCall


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
