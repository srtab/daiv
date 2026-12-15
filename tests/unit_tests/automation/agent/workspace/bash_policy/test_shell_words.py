"""Unit tests for reading a word into what bash passes for it."""

from __future__ import annotations

import pytest

from automation.agent.workspace.bash_policy.shell_words import ExpansionBudget, ShellWord, WordExpansionError


class TestQuoteRemoval:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("git", "git"),
            ("'git'", "git"),
            ('"git"', "git"),
            ("g'i't", "git"),
            (r"\git", "git"),
            (r"g\it", "git"),
            (r"$'\x67it'", "git"),
            (r"$'it\'s'", "it's"),
            ('$"git"', "git"),
            ("'a b'", "a b"),
            (r'"a \"b\" \$c \x"', r'a "b" $c \x'),
            ("'it'\\''s'", "it's"),
            ("a\\\nb", "ab"),
            ('"$HOME"/x', "$HOME/x"),
            ("'$(git push)'", "$(git push)"),
            ("\"$(echo 'a b')\"", "$(echo 'a b')"),
            ("`echo 'a'`", "`echo 'a'`"),
            ("${x:-'a'}", "${x:-'a'}"),
            ("$$'a'", "$$a"),
            ("$$$'a'", "$$a"),
            ('$$"a"', "$$a"),
        ],
    )
    def test_quotes_and_escapes_are_removed_and_expansions_kept_as_written(self, raw, expected):
        assert ShellWord(raw).expand() == (expected,)

    def test_a_command_substitution_is_kept_whole_as_parable_reads_it(self):
        raw = "$(case x in a) echo {a,b};; esac)"
        assert ShellWord(raw).expand() == (raw,)

    def test_unquoted_keeps_braces(self):
        assert ShellWord("'git push' {a,b}").unquoted() == "git push {a,b}"

    def test_a_quoted_empty_word_is_kept(self):
        assert ShellWord("''").expand() == ("",)


class TestBraceExpansion:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("{push,}", ("push",)),
            ("pu{sh,ll}", ("push", "pull")),
            ("{a,b}{c,d}", ("ac", "ad", "bc", "bd")),
            ("{a,b{c,d}}", ("a", "bc", "bd")),
            ("config.yml{,.bak}", ("config.yml", "config.yml.bak")),
            ("{'',a}", ("", "a")),
            ("{,}", ()),
            ("x{1..3}", ("x1", "x2", "x3")),
            ("{3..1}", ("3", "2", "1")),
            ("{01..03}", ("01", "02", "03")),
            ("{1..7..3}", ("1", "4", "7")),
            ("{a..c}", ("a", "b", "c")),
            ("{p..p}ush", ("push",)),
            ("{a,$(echo b,c)}", ("a", "$(echo b,c)")),
            ("{x}{a,b}", ("{x}a", "{x}b")),
            ("{a{b,c}", ("{ab", "{ac")),
            ("{a{b{c,d}}}", ("{a{bc}}", "{a{bd}}")),
            ("{{1..2}}", ("{1}", "{2}")),
        ],
    )
    def test_braces_expand_as_bash_expands_them(self, raw, expected):
        assert ShellWord(raw).expand() == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("'{a,b}'", "{a,b}"),
            ('"{a,b}"', "{a,b}"),
            (r"\{a,b}", "{a,b}"),
            (r"{a\,b}", "{a,b}"),
            ("{}", "{}"),
            ("{x}", "{x}"),
            ("{a,b", "{a,b"),
            ("${x,y}", "${x,y}"),
            ("$${a,b}", "$${a,b}"),
            ("{1..a}", "{1..a}"),
            ("{ab..c}", "{ab..c}"),
        ],
    )
    def test_braces_that_do_not_expand_are_kept(self, raw, expected):
        assert ShellWord(raw).expand() == (expected,)

    @pytest.mark.parametrize("raw", ["{a,b}" * 17, "{1..1000000}"])
    def test_an_expansion_into_too_many_words_fails(self, raw):
        with pytest.raises(WordExpansionError, match="too many words"):
            ShellWord(raw).expand()

    def test_the_words_given_one_budget_share_it(self):
        budget = ExpansionBudget(10)
        assert ShellWord("{a,b}").expand(budget) == ("a", "b")
        with pytest.raises(WordExpansionError, match="too many words"):
            ShellWord("abc").expand(budget)
