from typing import TYPE_CHECKING

import pytest

from automation.agent.hooks.conditions import HookCondition
from tests.unit_tests.automation.agent.hooks.test_tools import call

if TYPE_CHECKING:
    from automation.agent.hooks.tools import ToolCall


def edit(path: str) -> ToolCall:
    return call("edit_file", file_path=path)


class TestBash:
    @pytest.mark.parametrize(
        ("rule", "command", "fits"),
        [
            ("Bash(git *)", "ls && git push", True),
            ("Bash(git *)", "ls", False),
            ("Bash(git *)", "git", True),
            ("Bash(git:*)", "git push", True),
            ("Bash(git *)", "gitk", False),
            ("Bash(git *)", "FOO=bar git push", True),
            ("Bash(npm test)", "npm test > out.txt", True),
            ("Bash(npm test)", "npm test unit", False),
            ("Bash(* --force)", "git push --force", True),
            ("Bash(* --force)", "git push", False),
            ("Bash(rm *)", "if ls; then rm x; fi", True),
            ("Bash(rm *)", "'rm' x", True),
            ("Bash(rm *)", "r\\m x", True),
            ("Bash(rm *)", "[ -f x ] && ls", False),
            ("Bash", "ls", True),
            ("Bash(*)", "ls", True),
            ("Bash(:*)", "rm x", True),
            ("Bash(rm *)", "bash -c 'rm x'", False),
        ],
    )
    def test_it_looks_at_each_command(self, rule, command, fits):
        assert HookCondition(rule).fits(call("bash", command=command)) is fits

    @pytest.mark.parametrize(
        ("rule", "command", "fits"),
        [
            ("Bash(rm *)", "echo $(rm -rf /)", True),
            ("Bash(rm *)", "echo `rm x`", True),
            ("Bash(rm *)", 'echo "$(rm x)"', True),
            ("Bash(rm *)", "diff <(rm x) y", True),
            ("Bash(rm *)", "echo '$(rm x)'", False),
            ("Bash(rm *)", "echo $(date)", False),
            ("Bash(rm *)", 'echo $(git log --format="%H a") x', False),
            ("Bash(git push *)", "echo $(date)", True),
            ("Bash(git push *)", "echo $HOME", True),
            ("Bash(git push *)", "echo hi", False),
        ],
    )
    def test_it_looks_into_substitutions(self, rule, command, fits):
        assert HookCondition(rule).fits(call("bash", command=command)) is fits

    @pytest.mark.parametrize(
        ("command", "fits"),
        [
            ("timeout 5 rm x", True),
            ("timeout -s KILL 5 rm x", True),
            ("timeout .5 rm x", True),
            ("nice -n 5 timeout 3 rm x", True),
            ("stdbuf -oL rm x", True),
            ("ls | xargs rm", True),
            ("ls | xargs -n1 rm", False),
            ("command rm x", True),
            ("command -v rm", False),
            ("nohup ls rm", False),
        ],
    )
    def test_it_looks_past_wrappers(self, command, fits):
        assert HookCondition("Bash(rm *)").fits(call("bash", command=command)) is fits

    @pytest.mark.parametrize(
        "command",
        [
            "echo 'oops",
            "$TOOL x",
            "{rm,x}",
            'echo $(echo "a" $(date))',
            "echo $((1 + 2))",
            "cat <<E\nit's $(rm x)\nE",
            "ls # it's\necho $(rm x)",
            "echo $'it\\'s' $(rm x)",
            "timeout " * 100,
        ],
    )
    def test_a_command_it_cannot_split_fits(self, command):
        assert HookCondition("Bash(rm *)").fits(call("bash", command=command))

    def test_a_call_without_a_command_fits(self):
        assert HookCondition("Bash(rm *)").fits(call("bash"))


class TestPaths:
    @pytest.mark.parametrize(
        ("rule", "path", "fits"),
        [
            ("Edit(src/**)", "/workspace/repo/src/a/b.py", True),
            ("Edit(src/**)", "/workspace/repo/lib/src/b.py", False),
            ("Edit(src/**)", "/workspace/repo/lib/../src/b.py", True),
            ("Edit(**/src/**)", "/workspace/repo/lib/src/b.py", True),
            ("Edit(/src/**)", "/workspace/repo/src/b.py", True),
            ("Edit(src/)", "/workspace/repo/src/b.py", True),
            ("Edit(src/*)", "/workspace/repo/src", False),
            ("Edit(*.ts)", "/workspace/repo/a/b.ts", True),
            ("Edit(*.ts)", "/workspace/repo/a/b.py", False),
            ("Edit(.env)", "/workspace/repo/a/.env", True),
            ("Edit(./a.py)", "/workspace/repo/b/a.py", False),
            ("Edit(//workspace/tmp/**)", "/workspace/tmp/x", True),
            ("Edit(//workspace/tmp/**)", "/workspace/repo/workspace/tmp/x", False),
            ("Edit(*.ts)", "/workspace/repos/group/other/a/b.ts", True),
            ("Edit(*.ts)", "/workspace/repos/group/other/a/b.py", False),
            ("Edit(src/**)", "/workspace/repos/group/other/src/b.py", True),
            ("Edit(/src/**)", "/workspace/repos/group/sub/other/src/b.py", True),
            ("Edit(src/**)", "/workspace/repos/group/other/lib/b.py", False),
            ("Edit(src/**)", "/workspace/repo\\src/b.py", True),
        ],
    )
    def test_a_pattern_starts_at_the_repository(self, rule, path, fits):
        assert HookCondition(rule).fits(edit(path)) is fits

    @pytest.mark.parametrize("rule", ["Edit(!src/**)", "Edit(~/x)", "Edit(a\\ b)", f"Edit({'a' * 2000})"])
    def test_a_pattern_it_cannot_read_fits(self, rule):
        assert HookCondition(rule).fits(edit("/workspace/repo/x"))

    @pytest.mark.parametrize("rule", ["Edit(replace_all:true)", "Edit(old_string : a*)"])
    def test_a_rule_on_a_parameter_fits(self, rule):
        assert HookCondition(rule).fits(edit("/workspace/repo/x"))

    def test_an_edit_path_covers_a_write(self):
        written = call("write_file", file_path="/workspace/repo/src/a.py", content="")

        assert HookCondition("Edit(src/**)").fits(written)
        assert not HookCondition("Edit(lib/**)").fits(written)
        assert not HookCondition("Edit").fits(written)

    def test_a_read_path_may_be_what_a_search_reads(self):
        assert HookCondition("Read(.env)").fits(call("grep", pattern="KEY"))


class TestOtherTools:
    @pytest.mark.parametrize(
        ("rule", "tool", "fits"),
        [
            ("Skill(review)", call("skill", skill="review"), True),
            ("Skill(review)", call("skill", skill="demo:review"), False),
            ("Skill(demo:review)", call("skill", skill="demo:review"), True),
            ("Skill(review *)", call("skill", skill="review", skill_args="12"), True),
            ("Task(explore)", call("task", description="Look", subagent_type="explore"), True),
            ("Agent(Explore)", call("task", description="Look", subagent_type="explore"), True),
            ("Agent(plan)", call("task", description="Look", subagent_type="explore"), False),
            ("Agent(model:opus)", call("task", description="Look", subagent_type="explore"), True),
            ("Agent(model : opus)", call("task", description="Look", subagent_type="explore"), True),
            ("WebFetch(domain:bad.example)", call("web_fetch", url="https://good.example/"), False),
            ("WebFetch(domain:bad.example)", call("web_fetch", url="https://BAD.example./x"), True),
            ("WebFetch(domain:*.bad.example)", call("web_fetch", url="https://a.b.bad.example/"), True),
            ("WebFetch(domain:*.bad.example)", call("web_fetch", url="https://bad.example/"), False),
            ("WebFetch(domain:bad.*)", call("web_fetch", url="https://bad.good.example/"), False),
            ("WebFetch(domain:bad.example)", call("web_fetch", url="nonsense"), True),
            ("mcp__db", call("mcp__db__query"), True),
            ("mcp__db__*", call("mcp__db__query"), True),
            ("mcp__db__drop", call("mcp__db__query"), False),
            ("mcp__db__query(table:users)", call("mcp__db__query", table="x"), True),
            ("Read", call("bash", command="ls"), False),
            ("Read(x)", call("bash", command="ls"), False),
        ],
    )
    def test_a_rule_names_a_tool_and_what_it_is_called_with(self, rule, tool, fits):
        assert HookCondition(rule).fits(tool) is fits

    @pytest.mark.parametrize(
        "rule", ["", "Bash(", "Bash(ls) || Read", "Bash Read", "Bash(command:rm *)", "Bash(a | b)"]
    )
    def test_a_rule_it_cannot_read_fits(self, rule):
        assert HookCondition(rule).fits(call("bash", command="date"))
