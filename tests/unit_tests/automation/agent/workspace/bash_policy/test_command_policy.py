"""Unit tests for the command policy evaluator."""

from __future__ import annotations

import pytest

from automation.agent.workspace.bash_policy.command_parser import ExecutableSegment, parse_command
from automation.agent.workspace.bash_policy.command_policy import (
    CommandPolicy,
    DenialReason,
    evaluate_command_policy,
    parse_rule,
)


def _seg(argv: tuple[str, ...]) -> ExecutableSegment:
    """Helper to build a minimal ExecutableSegment for testing."""
    return ExecutableSegment(argv=argv, raw=" ".join(argv))


class TestParseRule:
    def test_simple_two_token(self):
        assert parse_rule("git commit") == ("git", "commit")

    def test_normalises_to_lowercase(self):
        assert parse_rule("Git Commit") == ("git", "commit")

    def test_extra_whitespace_stripped(self):
        assert parse_rule("  git   push  ") == ("git", "push")

    def test_single_token(self):
        assert parse_rule("rm") == ("rm",)

    def test_empty_string(self):
        assert parse_rule("") == ()


class TestDefaultDisallowRules:
    """Verify that DEFAULT_DISALLOW_RULES blocks the expected built-in cases."""

    @pytest.mark.parametrize(
        "argv",
        [
            ("git", "commit", "-m", "msg"),
            ("git", "push", "origin", "main"),
            ("git", "push", "--force"),
            ("git", "push", "--force-with-lease"),
            ("git", "reset", "--hard"),
            ("git", "reset", "--soft", "HEAD~1"),
            ("git", "rebase", "-i", "HEAD~3"),
            ("git", "clean", "-f"),
            ("git", "clean", "-fd"),
            ("git", "clean", "-fdx"),
            ("git", "branch", "-D", "feature"),
            ("git", "branch", "--delete", "feature"),
            ("git", "tag", "-d", "v1.0"),
            ("git", "tag", "--delete", "v1.0"),
            ("git", "config", "--global", "user.email", "x@y.com"),
            ("git", "config", "--local", "user.name", "Test"),
            ("git", "merge", "origin/main"),
            ("git", "merge", "--continue"),
            ("git", "merge", "--squash", "--no-commit", "origin/main"),
            ("git", "merge", "--no-commit", "--commit", "origin/main"),
            ("git", "merge", "-m", "--no-commit", "origin/main"),
            ("git", "merge", "--no-commit", "origin/main"),
            ("git", "merge", "--no-commit", "--no-ff", "--ff", "origin/main"),
            ("git", "merge", "--no-commit", "--no-ff", "--comm", "origin/main"),
            ("git", "merge", "--no-commit", "--no-ff", "--squ", "origin/main"),
            ("git", "merge", "--into-name", "--no-commit", "--no-ff", "origin/main"),
            ("git", "merge", "-X", "--no-commit", "--no-ff", "origin/main"),
            ("git", "--namespace", "--no-commit", "merge", "--no-ff", "origin/main"),
            ("git", "merge", "--abort", "--no-commit", "--no-ff", "origin/main"),
            ("git", "-C", "/repo", "checkout", "main"),
            ("git", "pull"),
            ("git", "cherry-pick", "abc123"),
            ("git", "revert", "HEAD"),
            ("git", "am", "patch.mbox"),
            ("git", "checkout", "main"),
            ("git", "checkout", "-b", "new"),
            ("git", "checkout", "--", "file.py"),
            ("git", "switch", "main"),
            ("git", "stage", "file.py"),
            ("git", "read-tree", "-m", "HEAD"),
        ],
    )
    def test_default_disallow_blocks(self, argv):
        result = evaluate_command_policy([_seg(argv)], CommandPolicy())
        assert not result.allowed
        assert result.denial_reason == DenialReason.DEFAULT_DISALLOW

    @pytest.mark.parametrize(
        "argv",
        [
            ("pytest", "tests/"),
            ("python", "-m", "pytest"),
            ("git", "status"),
            ("git", "diff"),
            ("git", "log", "--oneline"),
            ("git", "show", "HEAD"),
            ("git", "fetch", "--dry-run"),
            ("git", "fetch", "origin", "main"),
            ("git", "merge", "--no-commit", "--no-ff", "origin/main"),
            ("git", "-C", "/repo", "merge", "--no-commit", "--no-ff", "origin/main"),
            ("git", "merge", "--no-ff", "--no-commit", "-X", "theirs", "--no-edit", "origin/main"),
            ("git", "merge", "--no-commit", "--no-ff", "--strategy-option=theirs", "origin/main"),
            ("git", "merge", "--abort"),
            ("git", "-C", "/repo", "merge", "--abort"),
            ("git", "merge-base", "origin/main", "HEAD"),
            ("git", "log", "--merge", "-p", "--", "file.py"),
            ("git", "restore", "--theirs", "file.py"),
            ("git", "restore", "--source=origin/main", "file.py"),
            ("git", "log", "--grep", "revert"),
            ("git", "grep", "-n", "checkout"),
            ("git", "show", "HEAD", "--", "stage"),
            ("echo", "hello"),
            ("make", "lint"),
            ("ruff", "check", "."),
            ("mypy", "daiv/"),
        ],
    )
    def test_safe_commands_allowed(self, argv):
        result = evaluate_command_policy([_seg(argv)], CommandPolicy())
        assert result.allowed


class TestPrecedence:
    """Verify disallow > allow > default."""

    def test_global_disallow_blocks_otherwise_allowed(self):
        policy = CommandPolicy(disallow=[("rm", "-rf")])
        segments = [_seg(("rm", "-rf", "/workspace/test"))]
        result = evaluate_command_policy(segments, policy)
        assert not result.allowed
        assert result.denial_reason == DenialReason.GLOBAL_DISALLOW

    def test_allow_does_not_override_default_disallow(self):
        """Allow rules cannot whitelist built-in blocked commands."""
        policy = CommandPolicy(allow=[("git", "commit")])
        segments = [_seg(("git", "commit", "-m", "msg"))]
        result = evaluate_command_policy(segments, policy)
        assert not result.allowed
        assert result.denial_reason == DenialReason.DEFAULT_DISALLOW

    def test_allow_does_not_override_global_disallow(self):
        """Allow rules cannot override global disallow rules."""
        policy = CommandPolicy(disallow=[("danger", "cmd")], allow=[("danger", "cmd")])
        result = evaluate_command_policy([_seg(("danger", "cmd", "--flag"))], policy)
        assert not result.allowed
        assert result.denial_reason == DenialReason.GLOBAL_DISALLOW

    def test_empty_policy_uses_defaults(self):
        policy = CommandPolicy()
        # pytest is safe by default
        result = evaluate_command_policy([_seg(("pytest",))], policy)
        assert result.allowed


class TestChainEnforcement:
    """The full invocation is blocked if any segment is denied."""

    def test_safe_plus_denied_blocks_all(self):
        policy = CommandPolicy()
        segments = [_seg(("pytest", "tests")), _seg(("git", "push", "origin", "main"))]
        result = evaluate_command_policy(segments, policy)
        assert not result.allowed

    def test_multiple_safe_all_allowed(self):
        policy = CommandPolicy()
        segments = [_seg(("pytest",)), _seg(("echo", "ok")), _seg(("make", "lint"))]
        result = evaluate_command_policy(segments, policy)
        assert result.allowed

    def test_denied_segment_reported_correctly(self):
        policy = CommandPolicy()
        segments = [_seg(("echo", "safe")), _seg(("git", "commit", "-m", "x"))]
        result = evaluate_command_policy(segments, policy)
        assert not result.allowed
        assert "git" in (result.denied_segment or "")

    def test_first_denial_short_circuits(self):
        """Should return first denial, not necessarily the last."""
        policy = CommandPolicy(disallow=[("first-bad",), ("second-bad",)])
        segments = [_seg(("first-bad",)), _seg(("second-bad",))]
        result = evaluate_command_policy(segments, policy)
        assert not result.allowed
        assert "first-bad" in (result.matched_rule or "")


class TestPolicyResultAttributes:
    def test_denial_has_matched_rule(self):
        policy = CommandPolicy()
        result = evaluate_command_policy([_seg(("git", "commit"))], policy)
        assert result.matched_rule is not None
        assert "git" in result.matched_rule

    def test_allow_has_no_denial_fields(self):
        result = evaluate_command_policy([_seg(("echo", "hi"))], CommandPolicy())
        assert result.allowed
        assert result.denial_reason is None
        assert result.matched_rule is None
        assert result.denied_segment is None

    def test_prefix_matching_longer_argv(self):
        """Rule ("git", "push") should match argv ("git", "push", "--force")."""
        policy = CommandPolicy()
        result = evaluate_command_policy([_seg(("git", "push", "--force"))], policy)
        assert not result.allowed

    def test_partial_prefix_not_matched(self):
        """Rule ("git", "push") should NOT match ("git",) alone."""
        # "git" alone has no sub-command → doesn't match ("git", "push")
        policy = CommandPolicy()
        result = evaluate_command_policy([_seg(("git",))], policy)
        assert result.allowed


class TestFlagNormalization:
    """Policy matching should normalize short-flag order for bundled flags."""

    def test_short_flag_bundle_order_is_normalized(self):
        policy = CommandPolicy(disallow=[("rm", "-rf", "/")])
        result = evaluate_command_policy([_seg(("rm", "-fr", "/"))], policy)
        assert not result.allowed
        assert result.denial_reason == DenialReason.GLOBAL_DISALLOW

    def test_short_flag_bundle_order_is_normalized_with_case(self):
        policy = CommandPolicy(disallow=[("mycmd", "-ab")])
        result = evaluate_command_policy([_seg(("mycmd", "-Ba"))], policy)
        assert not result.allowed
        assert result.denial_reason == DenialReason.GLOBAL_DISALLOW

    def test_long_options_are_not_reordered(self):
        policy = CommandPolicy(disallow=[("mycmd", "--ab")])
        result = evaluate_command_policy([_seg(("mycmd", "--ba"))], policy)
        assert result.allowed

    def test_non_alpha_short_tokens_are_not_reordered(self):
        policy = CommandPolicy(disallow=[("mycmd", "-a1")])
        result = evaluate_command_policy([_seg(("mycmd", "-1a"))], policy)
        assert result.allowed

    def test_duplicate_flags_are_deduplicated(self):
        """Verify that -rrf is normalized to -fr (sorted + deduplicated)."""
        policy = CommandPolicy(disallow=[("rm", "-rf")])
        result = evaluate_command_policy([_seg(("rm", "-rrf", "/"))], policy)
        assert not result.allowed
        assert result.denial_reason == DenialReason.GLOBAL_DISALLOW

    def test_duplicate_flags_in_rule_matches_single_occurrence(self):
        """Verify that rule -rrf matches command -rf."""
        policy = CommandPolicy(disallow=[("rm", "-rrf")])
        result = evaluate_command_policy([_seg(("rm", "-rf", "/"))], policy)
        assert not result.allowed
        assert result.denial_reason == DenialReason.GLOBAL_DISALLOW


class TestGlobalFlagsBeforeSubcommand:
    """Disallow rules must match even when global flags precede the subcommand."""

    @pytest.mark.parametrize(
        "argv",
        [
            # git -C <path> places a flag+value before the subcommand
            ("git", "-C", "/repo", "commit", "-m", "msg"),
            ("git", "-C", "/repo", "push", "origin", "main"),
            ("git", "-C", "/repo", "reset", "--hard"),
            ("git", "-C", "/repo", "rebase", "-i", "HEAD~3"),
            ("git", "-C", "/repo", "clean", "-fd"),
            ("git", "-C", "/repo", "config", "user.email", "x@y.com"),
            # git -c key=val sets a config value before the subcommand
            ("git", "-c", "user.name=test", "commit", "-m", "msg"),
            ("git", "-c", "user.name=test", "push", "origin", "main"),
            # branch/tag deletion rules still match with global flags
            ("git", "-C", "/repo", "branch", "-D", "feature"),
            ("git", "-C", "/repo", "branch", "--delete", "feature"),
            ("git", "-C", "/repo", "tag", "-d", "v1.0"),
            ("git", "-C", "/repo", "tag", "--delete", "v1.0"),
            ("git", "--no-pager", "-P", "commit", "-m", "msg"),
            ("git", "--git-dir=/repo/.git", "push"),
            ("git", "--git-dir", "/repo/.git", "--work-tree", "/repo", "push"),
            ("git", "--attr-source", "HEAD", "push", "origin", "HEAD"),
            ("git", "--attr-source=HEAD", "reset", "--hard"),
            # An option the policy does not know may take a value, so the rule matches anywhere after it.
            ("git", "--shallow-file", "x", "commit", "-am", "msg"),
            ("git", "--unknown-option", "checkout", "main"),
        ],
    )
    def test_global_flags_do_not_bypass_disallow(self, argv):
        result = evaluate_command_policy([_seg(argv)], CommandPolicy())
        assert not result.allowed
        assert result.denial_reason == DenialReason.DEFAULT_DISALLOW

    @pytest.mark.parametrize(
        "argv",
        [
            ("git", "-C", "/repo", "status"),
            ("git", "-C", "/repo", "diff"),
            ("git", "-C", "/repo", "log", "--oneline"),
            ("git", "-C", "/repo", "show", "HEAD"),
            ("git", "-c", "color.ui=always", "status"),
        ],
    )
    def test_safe_commands_with_global_flags_still_allowed(self, argv):
        result = evaluate_command_policy([_seg(argv)], CommandPolicy())
        assert result.allowed


class TestWrappedCommands:
    """A wrapper does not hide the command it runs from the rules."""

    @pytest.mark.parametrize(
        "command",
        [
            "nohup git push origin main",
            "env git push origin main",
            "env -i FOO=1 git push",
            "setsid nohup git push origin main > /workspace/tmp/x.log 2>&1 < /dev/null &",
            "cd /workspace/repo && PORT=3000 setsid nohup env FOO=1 git push > /workspace/tmp/x.log 2>&1 &",
            "nice -n 5 git push",
            "ionice -c 3 git push",
            "timeout -s KILL 10 git push",
            "stdbuf -oL git push",
            "nohup time -p git push",
            "command git push",
            "exec git push",
            "builtin command git push",
            "echo x | xargs -n1 git push",
            "sudo -u root git push",
            "doas git push",
            "chroot / git push",
            "flock /workspace/tmp/lock git push",
            "flock /workspace/tmp/lock -c 'git push'",
            "unbuffer git push",
            "script -qc 'git push' /dev/null",
            "bash -c 'git push'",
            'sh -c "cd /workspace/repo && git push"',
            "eval 'git push'",
            "eval git push",
            "timeout 60 bash -lc 'nohup git push &'",
            "nohup gh pr create",
            "nohup git -C /workspace/repo commit -m wip",
        ],
    )
    def test_a_wrapped_disallowed_command_is_denied(self, command):
        result = evaluate_command_policy(parse_command(command), CommandPolicy())
        assert not result.allowed
        assert result.denial_reason == DenialReason.DEFAULT_DISALLOW

    @pytest.mark.parametrize(
        "command",
        [
            "cd /workspace/repo/web && PORT=3000 setsid nohup npm run dev > /workspace/tmp/dev.log 2>&1 < /dev/null &",
            "setsid nohup python -m http.server 8000 > /workspace/tmp/http.log 2>&1 < /dev/null &",
            "timeout 300 bash -lc 'npm test'",
            "command -v gh",
            "find . -name '*.pyc' -print0 | xargs -0 rm -f",
            "nohup echo git push",
        ],
    )
    def test_a_wrapped_allowed_command_is_allowed(self, command):
        assert evaluate_command_policy(parse_command(command), CommandPolicy()).allowed

    def test_a_configured_rule_matches_the_wrapped_command(self):
        result = evaluate_command_policy(
            parse_command("timeout 10 curl https://example.com"), CommandPolicy([("curl",)])
        )
        assert result.denial_reason == DenialReason.GLOBAL_DISALLOW

    def test_a_configured_rule_on_the_wrapper_still_matches(self):
        result = evaluate_command_policy(parse_command("sudo make install"), CommandPolicy([("sudo",)]))
        assert result.denial_reason == DenialReason.GLOBAL_DISALLOW


class TestWordsAsBashPassesThem:
    """Quotes, escapes, a path, brace expansion or a substitution do not hide a command from the rules."""

    @pytest.mark.parametrize(
        "command",
        [
            "'git' push",
            '"git" push',
            r"\git push",
            'git "push"',
            r"git p\ush",
            "$'\\x67it' push",
            "/usr/bin/git push",
            "git {push,}",
            "git pu{sh,ll}",
            "'nohup' git push",
            "/usr/bin/env git push",
            "echo $(git push)",
            'echo "$(git push)"',
            "echo `git push`",
            "cat <(git push)",
            "FOO=$(git push) make",
            "bash -c \"echo '$(git push)'\"",
        ],
    )
    def test_a_disguised_disallowed_command_is_denied(self, command):
        result = evaluate_command_policy(parse_command(command), CommandPolicy())
        assert not result.allowed
        assert result.denial_reason == DenialReason.DEFAULT_DISALLOW

    @pytest.mark.parametrize(
        "command",
        [
            "echo 'git push'",
            "rg 'git push' docs/",
            "git log --grep 'revert'",
            "cp config.yml{,.bak}",
            'echo "$(date)" $HOME',
            "cat <<'EOF'\n$(git push)\nEOF",
            "/workspace/repo/node_modules/.bin/eslint src/",
        ],
    )
    def test_an_allowed_command_is_still_allowed(self, command):
        assert evaluate_command_policy(parse_command(command), CommandPolicy()).allowed

    def test_a_configured_rule_matches_a_quoted_argument(self):
        result = evaluate_command_policy(parse_command("npm 'publish'"), CommandPolicy([("npm", "publish")]))
        assert result.denial_reason == DenialReason.GLOBAL_DISALLOW
