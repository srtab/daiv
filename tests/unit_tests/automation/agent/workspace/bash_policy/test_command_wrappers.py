"""Unit tests for reading the command a wrapper runs."""

from __future__ import annotations

import pytest

from automation.agent.workspace.bash_policy.command_wrappers import COMMAND_WRAPPERS, WrappedCommand, WrapperParseError


def _wrapped(*argv: str) -> WrappedCommand | None:
    return COMMAND_WRAPPERS[argv[0]].wrapped(argv)


class TestPrefixWrappers:
    @pytest.mark.parametrize(
        "argv",
        [
            ("nohup", "git", "push"),
            ("nohup", "--", "git", "push"),
            ("setsid", "-f", "-w", "git", "push"),
            ("setsid", "--fork", "git", "push"),
            ("env", "git", "push"),
            ("env", "-i", "FOO=1", "BAR=2", "git", "push"),
            ("env", "-u", "HOME", "-C", "/workspace", "git", "push"),
            ("env", "--unset=HOME", "--chdir", "/workspace", "-", "git", "push"),
            ("env", "-iuHOME", "--ignore-signal", "git", "push"),
            ("nice", "git", "push"),
            ("nice", "-n", "5", "git", "push"),
            ("nice", "-n5", "git", "push"),
            ("nice", "-10", "git", "push"),
            ("nice", "--adjustment=5", "git", "push"),
            ("ionice", "-c", "3", "-n", "7", "git", "push"),
            ("ionice", "-c3", "-t", "git", "push"),
            ("timeout", "10", "git", "push"),
            ("timeout", "-s", "KILL", "-k", "5", "10s", "git", "push"),
            ("timeout", "--signal=KILL", "--preserve-status", "10s", "git", "push"),
            ("stdbuf", "-oL", "-e", "0", "git", "push"),
            ("stdbuf", "--output=L", "git", "push"),
            ("time", "-p", "git", "push"),
            ("time", "-f", "%e", "-o", "/workspace/tmp/t", "git", "push"),
            ("command", "git", "push"),
            ("command", "-p", "git", "push"),
            ("exec", "git", "push"),
            ("exec", "-a", "name", "-c", "git", "push"),
            ("builtin", "git", "push"),
            ("xargs", "git", "push"),
            ("xargs", "-0", "-r", "-n1", "-P", "4", "git", "push"),
            ("xargs", "-i", "git", "push"),
            ("xargs", "--max-args=1", "--null", "--replace", "git", "push"),
            ("sudo", "git", "push"),
            ("sudo", "-u", "root", "-E", "HOME=/root", "git", "push"),
            ("doas", "-u", "root", "git", "push"),
            ("chroot", "/", "git", "push"),
            ("chroot", "--userspec=1:1", "/", "git", "push"),
            ("flock", "/workspace/tmp/lock", "git", "push"),
            ("flock", "-w", "5", "-x", "/workspace/tmp/lock", "git", "push"),
            ("unbuffer", "-p", "git", "push"),
        ],
    )
    def test_reads_the_command_past_options_operands_and_assignments(self, argv):
        assert _wrapped(*argv) == WrappedCommand(argv=("git", "push"))

    def test_the_command_keeps_its_own_options(self):
        assert _wrapped("xargs", "-I{}", "git", "push", "-f", "{}") == WrappedCommand(argv=("git", "push", "-f", "{}"))

    @pytest.mark.parametrize(
        "argv",
        [
            ("nohup",),
            ("env",),
            ("env", "-i", "FOO=1"),
            ("timeout", "10"),
            ("xargs", "-0"),
            ("command", "-v", "gh"),
            ("command", "-pV", "git"),
            ("exec",),
            ("chroot", "--help"),
            ("flock", "3"),
            ("nice", "--help"),
        ],
    )
    def test_runs_no_command(self, argv):
        assert _wrapped(*argv) is None

    @pytest.mark.parametrize(
        "argv",
        [
            ("sudo", "-s", "git push"),
            ("sudo", "-i", "git", "push"),
            ("sudo", "-u", "nobody", "--login", "git push"),
            ("sudo", "--shell", "--", "git", "push"),
        ],
    )
    def test_a_shell_mode_runs_the_command_words_as_a_script(self, argv):
        assert _wrapped(*argv) == WrappedCommand(script="git push")

    @pytest.mark.parametrize(
        "argv", [("sudo", "-s"), ("sudo", "-i"), ("doas", "-s"), ("chroot", "/"), ("chroot", "--userspec=a:b", "/")]
    )
    def test_a_shell_with_no_command_runs_its_input(self, argv):
        assert _wrapped(*argv) == WrappedCommand(reads_stdin=True)

    @pytest.mark.parametrize(
        ("argv", "match"),
        [
            (("timeout", "--sig", "KILL", "10", "git", "push"), "timeout runs: unknown option '--sig'"),
            (("nohup", "-x", "git", "push"), "nohup runs: unknown option '-x'"),
            (("setsid", "--fork=1", "git", "push"), "unknown option '--fork=1'"),
            (("env", "-S", "git push"), "unknown option '-S'"),
            (("env", "--split-string=git push"), "unknown option '--split-string=git push'"),
            (("nice", "--5", "git", "push"), "unknown option '--5'"),
            (("timeout", "-s"), "option '-s' needs a value"),
            (("stdbuf", "--output"), "option '--output' needs a value"),
        ],
    )
    def test_an_option_it_cannot_read_fails_closed(self, argv, match):
        with pytest.raises(WrapperParseError, match=match):
            _wrapped(*argv)


class TestCommandStrings:
    @pytest.mark.parametrize(
        "argv",
        [
            ("bash", "-c", "git push"),
            ("sh", "-c", "git push"),
            ("bash", "-lc", "git push"),
            ("bash", "-e", "-o", "pipefail", "+O", "extglob", "-c", "git push"),
            ("bash", "--norc", "-c", "-x", "git push", "name", "arg"),
            ("dash", "-c", "git push"),
            ("zsh", "-c", "git push"),
            ("ksh", "-c", "git push"),
            ("eval", "git push"),
            ("eval", "git", "push"),
            ("eval", "--", "git", "push"),
            ("script", "-q", "-c", "git push", "/dev/null"),
            ("script", "/dev/null", "--command", "git push"),
            ("script", "-qc", "git push", "/dev/null"),
            ("script", "--command=git push", "/dev/null"),
            ("flock", "/workspace/tmp/lock", "-c", "git push"),
            ("flock", "-n", "/workspace/tmp/lock", "--command", "git push"),
            ("trap", "git push", "EXIT"),
            ("trap", "--", "git push", "INT", "TERM"),
        ],
    )
    def test_reads_the_command_string(self, argv):
        assert _wrapped(*argv) == WrappedCommand(script="git push")

    @pytest.mark.parametrize(
        "argv",
        [
            ("bash", "--version"),
            ("bash", "-c"),
            ("script", "/dev/null"),
            ("eval",),
            ("trap", "-", "EXIT"),
            ("trap", "", "INT"),
            ("trap", "EXIT"),
            ("trap", "-p"),
            ("alias", "-p"),
            ("alias", "ll"),
            ("source",),
        ],
    )
    def test_runs_no_command_it_can_see(self, argv):
        assert _wrapped(*argv) is None

    @pytest.mark.parametrize(
        "argv",
        [
            ("bash", "script.sh"),
            ("bash", "-e", "--", "script.sh", "arg"),
            ("source", "script.sh", "arg"),
            (".", "script.sh"),
            ("source", "--", "script.sh"),
        ],
    )
    def test_a_shell_or_source_runs_the_script_file_its_operand_names(self, argv):
        assert _wrapped(*argv) == WrappedCommand(script_file="script.sh")

    @pytest.mark.parametrize(
        "argv", [("bash",), ("sh", "-s"), ("sh", "-s", "arg"), ("bash", "-o", "pipefail"), ("bash", "-")]
    )
    def test_a_shell_with_no_script_operand_runs_its_input(self, argv):
        assert _wrapped(*argv) == WrappedCommand(reads_stdin=True)

    def test_alias_definitions_are_read_as_one_script(self):
        assert _wrapped("alias", "ll=ls -la", "p=git push") == WrappedCommand(script="ls -la\ngit push")

    @pytest.mark.parametrize(
        ("argv", "match"),
        [
            (("zsh", "--emulate", "sh", "-c", "git push"), "zsh runs: unknown option '--emulate'"),
            (("script", "-X", "-c", "git push"), "unknown option '-X'"),
            (("flock", "/workspace/tmp/lock", "-c"), "flock runs: '-c' needs a value"),
        ],
    )
    def test_a_command_string_it_cannot_read_fails_closed(self, argv, match):
        with pytest.raises(WrapperParseError, match=match):
            _wrapped(*argv)
