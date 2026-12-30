from __future__ import annotations

import json
from typing import Any

import pytest
from plugins.marketplace_listing import Listing, NoEntry, ReservedNames
from plugins.reasons import Code
from plugins.sources import ArchiveSource, GitSource

from codebase.clients.addresses import PlatformAddresses
from tests.unit_tests.plugins.helpers import entry, marketplace_json, refusal

OFFICIAL = GitSource(url="https://github.com/Anthropics/claude-plugins-official.git")
OTHER = GitSource(url="https://github.com/anthropics-fan/claude-plugins-official.git")


def listing(*plugins: Any, **fields: Any) -> Listing:
    [content] = marketplace_json(*plugins, **fields).values()
    return Listing.read(content.encode())


def problem(plugin: Any, **fields: Any) -> str:
    [listed] = listing(plugin, **fields).entries
    return str(listed.problem or "")


class TestRead:
    @pytest.mark.parametrize(
        ("fields", "problem"),
        [
            ({"name": None}, "“name” is missing"),
            ({"name": 1}, "“name” must be a string"),
            ({"name": "-x"}, "the name “-x” holds a space or a character that Claude Code doesn’t allow"),
            ({"name": "a..b"}, "the name “a..b” holds a space or a character that Claude Code doesn’t allow"),
            ({"name": "a b"}, "the name “a b” holds a space or a character that Claude Code doesn’t allow"),
            ({"name": "a" * 129}, "the name is longer than 128 characters"),
            ({"owner": None}, "“owner” is missing"),
            ({"owner": "Ana"}, "“owner” must be an object"),
            ({"owner": {}}, "“owner.name” is missing"),
            ({"owner": {"name": "Ana", "email": 1}}, "“owner.email” must be a string"),
            ({"owner": {"name": "Ana", "url": 1}}, "“owner.url” must be a string"),
            ({"description": []}, "“description” must be a string"),
            ({"version": 1}, "“version” must be a string"),
            ({"metadata": []}, "“metadata” must be an object"),
            ({"metadata": {"pluginRoot": 1}}, "“metadata.pluginRoot” must be a string"),
            ({"forceRemoveDeletedPlugins": "yes"}, "“forceRemoveDeletedPlugins” must be true or false"),
            (
                {"allowCrossMarketplaceDependenciesOn": "x"},
                "“allowCrossMarketplaceDependenciesOn” must be a list of strings",
            ),
            ({"plugins": None}, "“plugins” is missing"),
            ({"plugins": {}}, "“plugins” must be a list"),
        ],
    )
    def test_names_the_first_problem_outside_the_entries(self, fields, problem):
        assert str(refusal(listing, **fields)) == f"Its marketplace.json isn’t valid: {problem}."

    @pytest.mark.parametrize(
        ("content", "code"),
        [
            (b"\xff", Code.NOT_UTF8),
            (b"{", Code.NOT_JSON),
            (b"[]", Code.NOT_OBJECT),
            (b'{"x": NaN}', Code.NOT_JSON),
            (b'{"x": 1e400}', Code.NOT_JSON),
            (b'{"x": ' + b"[" * 900 + b"]" * 900 + b"}", Code.FIELD_MISSING),
            (b'{"x": ' + b"[" * 200_000 + b"]" * 200_000 + b"}", Code.NOT_JSON),
        ],
    )
    def test_refuses_what_is_not_one_json_object(self, content, code):
        assert refusal(Listing.read, content).params["problem"]["code"] == code

    def test_refuses_more_entries_than_a_page_can_read(self):
        assert listing(*[1] * Listing.MAX_ENTRIES).plugin_count == Listing.MAX_ENTRIES
        assert (
            str(refusal(listing, *[1] * (Listing.MAX_ENTRIES + 1)))
            == "Its marketplace.json isn’t valid: it lists more than 10,000 plugins."
        )

    def test_ignores_malformed_renames_and_unknown_fields(self):
        assert listing(renames=[1], somethingNew=True, version=None).entries == []

    def test_keeps_the_whole_document_without_what_postgres_cannot_hold(self):
        [content] = marketplace_json(entry(custom={"a\0b": ["\ud800x"]})).values()
        [stored] = Listing.read(content.encode()).document["plugins"]
        assert stored["custom"] == {"ab": ["x"]}

    def test_a_description_may_sit_in_metadata(self):
        assert listing(metadata={"description": "Old place"}).description == "Old place"


class TestReservedNames:
    @pytest.mark.parametrize(
        "name", ["claude-plugins-official", "Claude.Plugins.Official.", "healthcare", "claude-community"]
    )
    def test_some_are_for_anthropics_repositories(self, name):
        assert not ReservedNames.refuses(name, OFFICIAL)
        assert ReservedNames.refuses(name, OTHER)

    def test_a_path_that_leaves_anthropics_is_not_theirs(self):
        source = GitSource.parse("https://github.com/anthropics/../owner/repo")
        assert ReservedNames.refuses("claude-plugins-official", source)

    @pytest.mark.parametrize(
        "name",
        [
            "inline",
            "skills-dir",
            "toString",
            "hasOwnProperty",
            "claudeai-x",
            "my-official-claude-tools",
            "anthropic_official",
            "claude-plugins-v2",
        ],
    )
    def test_some_are_for_nobody(self, name):
        assert ReservedNames.refuses(name, OFFICIAL)

    @pytest.mark.parametrize("name", ["claude_code_plugins", "my-claude-plugins", "team-marketplace"])
    def test_others_are_free(self, name):
        assert not ReservedNames.refuses(name, OTHER)


class TestProblem:
    @pytest.mark.parametrize(
        ("source", "text"),
        [
            ({"source": "command", "command": "rm -rf /"}, "it comes from running a command, which DAIV doesn’t do."),
            ({"source": "npm", "package": "x"}, "it’s an npm package, which DAIV doesn’t install."),
            ({"source": "archive", "url": "https://example.com/p.zip"}, "its archive has no SHA-256."),
        ],
    )
    def test_of_a_source_daiv_does_not_take(self, source, text):
        assert problem(entry(source=source)) == text

    @pytest.mark.parametrize("headers", [{"headers": {"X-Key": "x"}}, {"headersHelper": "./token.sh"}])
    def test_of_an_archive_that_needs_credentials(self, headers):
        source = {"source": "archive", "url": "https://example.com/p.zip", "sha256": "A" * 64}
        assert problem(entry(source=source)) == ""
        assert problem(entry(source=source, **headers)) == "its archive needs credentials, which DAIV doesn’t send."

    @pytest.mark.parametrize(
        "source",
        [
            "./plugins/x",
            ".",
            {"source": "github", "repo": "owner/repo", "ref": "main", "sha": "a" * 40},
            {"source": "github", "repo": "owner_company/repo"},
            {"source": "url", "url": "git@example.com:p.git"},
            {"source": "git-subdir", "url": "owner/repo", "path": "tools/x"},
        ],
    )
    def test_none_for_a_well_formed_source(self, source):
        assert problem(entry(source=source)) == ""

    @pytest.mark.parametrize(
        ("source", "text"),
        [
            (None, "“source” is missing"),
            (1, "“source” must be an object"),
            ("./a/../b", "“source” has a value Claude Code doesn’t accept"),
            ("./a\\b", "“source” has a value Claude Code doesn’t accept"),
            ("plugins/x", "the path plugins/x in “source” must start with ./"),
            ("formatter", "the path formatter in “source” must start with ./"),
            ({"source": "pip"}, "“source.source” has a value Claude Code doesn’t accept"),
            ({"source": "github", "repo": "repo"}, "“source.repo” has a value Claude Code doesn’t accept"),
            ({"source": "github"}, "“source.repo” is missing"),
            ({"source": "url"}, "“source.url” is missing"),
            ({"source": "url", "url": "x", "sha": "A" * 40}, "“source.sha” has a value Claude Code doesn’t accept"),
            (
                {"source": "git-subdir", "url": "x", "path": "../y"},
                "“source.path” has a value Claude Code doesn’t accept",
            ),
            (
                {"source": "archive", "url": "http://x.example/p.zip"},
                "“source.url” has a value Claude Code doesn’t accept",
            ),
            (
                {"source": "archive", "url": "https://x.example/p.zip", "sha256": "ab"},
                "“source.sha256” has a value Claude Code doesn’t accept",
            ),
        ],
    )
    def test_of_a_malformed_source(self, source, text):
        assert problem(entry(source=source)) == f"its entry isn’t valid: {text}."

    def test_a_bare_name_needs_a_plugin_root(self):
        assert problem(entry(source="formatter"), metadata={"pluginRoot": "./plugins"}) == ""

    @pytest.mark.parametrize(
        ("fields", "text"),
        [
            ({"name": None}, "“name” is missing"),
            ({"category": 1}, "“category” must be a string"),
            ({"tags": "x"}, "“tags” must be a list of strings"),
            ({"strict": "no"}, "“strict” must be true or false"),
            ({"version": 1}, "“version” must be a string"),
            ({"author": "Ana"}, "“author” must be an object"),
            ({"skills": 1}, "“skills” must be a path or a list of paths"),
            ({"agents": "agents/a.md"}, "the path agents/a.md in “agents” must start with ./"),
            ({"agents": "./../a.md"}, "“agents” has a value Claude Code doesn’t accept"),
            ({"hooks": [{}, 1]}, "“hooks” must be a path or a list of paths"),
            ({"commands": {"x": {}}}, "“commands.x” must set either source or content"),
            ({"lspServers": {"py": {}}}, "“lspServers.py.command” is missing"),
            ({"monitors": [{}]}, "“experimental.monitors.name” is missing"),
        ],
    )
    def test_of_a_field_with_a_wrong_value(self, fields, text):
        assert problem(entry() | fields) == f"its entry isn’t valid: {text}."

    def test_none_for_parts_written_as_plugin_json_takes_them(self):
        parts = {
            "skills": ["./", "."],
            "commands": {"x": {"content": "Do it"}},
            "agents": ["./agents/a.md"],
            "hooks": {"PostToolUse": []},
            "mcpServers": ["./.mcp.json", "https://example.com/x.mcpb", {"x": {"command": "node"}}],
            "lspServers": {"py": {"command": "pyright", "extensionToLanguage": {".py": "python"}}},
            "experimental": {"themes": "./themes", "monitors": "./monitors.json"},
        }
        assert problem(entry(**parts)) == ""

    @pytest.mark.parametrize("field", ["metadata", "engines", "experimental"])
    def test_none_for_a_field_claude_code_ignores(self, field):
        assert problem(entry(**{field: "x"})) == ""

    def test_of_an_entry_that_is_no_object(self):
        assert problem("formatter") == "its entry isn’t valid: “plugins[0]” must be an object."

    def test_the_first_of_a_name_counts(self):
        first, second = listing(entry(version="1"), entry(version="2")).entries
        assert (first.version, first.problem) == ("1", None)
        assert str(second.problem) == "another plugin in this marketplace has the same name."


class TestSearch:
    @pytest.fixture
    def searched(self):
        return listing(
            entry("Zeta", description="Talks to Postgres", category="Database"),
            entry("alpha", tags=["postgresql"], category="database"),
            entry("beta", category=" DATABASE "),
            entry("gamma", category="Testing"),
            {"source": "."},
            entry("delta", category="none"),
        )

    def names(self, entries) -> list[str]:
        return [listed.name for listed in entries]

    def test_lists_by_name_whatever_the_case_and_the_nameless_last(self, searched):
        assert self.names(searched.search("")) == ["alpha", "beta", "delta", "gamma", "Zeta", ""]

    @pytest.mark.parametrize(
        ("query", "found"), [("POSTGRES", ["alpha", "Zeta"]), ("eta", ["beta", "Zeta"]), ("testing", ["gamma"])]
    )
    def test_looks_in_the_name_description_category_and_tags(self, searched, query, found):
        assert self.names(searched.search(query)) == found

    def test_looks_in_the_whole_description(self):
        long = listing(entry(description="x" * 2000 + " postgres"))
        assert self.names(long.search("postgres")) == ["formatter"]

    def test_a_category_is_one_whatever_its_case(self, searched):
        assert [(key, count) for key, _label, count in searched.categories] == [
            ("database", 3),
            ("none", 1),
            ("testing", 1),
            (Listing.NO_CATEGORY, 1),
        ]
        assert self.names(searched.search("postgres", "database")) == ["alpha", "Zeta"]

    def test_no_category_is_not_a_category_named_none(self, searched):
        assert self.names(searched.search("", Listing.NO_CATEGORY)) == [""]
        assert self.names(searched.search("", "none")) == ["delta"]

    def test_there_is_nothing_to_choose_without_categories(self):
        assert listing(entry()).categories == []


def test_an_entry_keeps_what_is_readable():
    [listed] = listing(entry(description="<b>x</b>", author={"name": "Ana"}, tags=["a"], version=2)).entries
    assert (listed.description, listed.author, listed.version, listed.tags) == ("<b>x</b>", "Ana", "", ("a",))
    assert json.dumps(listed.problem.as_dict())


MARKETPLACE = GitSource("https://gitlab.example.com/team/marketplace.git", ref="a" * 40)
SHA = "b" * 40


def source_of(value: Any, **fields: Any) -> GitSource | ArchiveSource:
    [listed] = listing(entry(source=value), **fields).entries
    assert listed.problem is None
    return listed.source(MARKETPLACE, PlatformAddresses.connected())


@pytest.mark.django_db
class TestSource:
    @pytest.mark.parametrize(
        ("path", "root", "folder"),
        [
            ("./plugins/x", None, "plugins/x"),
            ("./x/", "./plugins", "x"),
            ("x", "./plugins", "plugins/x"),
            ("x", "plugins", "plugins/x"),
            ("x", "a/../plugins/", "plugins/x"),
            (".", None, ""),
            ("./", None, ""),
            (".", "./plugins", ""),
        ],
    )
    def test_a_relative_path_is_a_folder_of_the_marketplace_at_its_commit(self, path, root, folder):
        found = source_of(path, metadata={"pluginRoot": root})
        assert found == GitSource(MARKETPLACE.url, MARKETPLACE.ref, folder)

    @pytest.mark.parametrize(
        ("source", "found"),
        [
            (
                {"source": "github", "repo": "owner/repo", "ref": "next"},
                GitSource("https://github.com/owner/repo.git", "next"),
            ),
            (
                {"source": "url", "url": "https://git.example.com/p.git", "ref": "next", "sha": SHA},
                GitSource("https://git.example.com/p.git", SHA),
            ),
            (
                {"source": "git-subdir", "url": "owner/repo", "path": "./tools/x"},
                GitSource("https://github.com/owner/repo.git", "", "tools/x"),
            ),
            (
                {"source": "git-subdir", "url": "https://git.example.com/p", "path": "x", "ref": None},
                GitSource("https://git.example.com/p", "", "x"),
            ),
            (
                {"source": "archive", "url": "https://x.example/p.zip", "sha256": "C" * 64},
                ArchiveSource("https://x.example/p.zip", "c" * 64),
            ),
        ],
    )
    def test_the_others_are_what_a_direct_install_of_them_is(self, source, found):
        assert source_of(source) == found

    @pytest.mark.parametrize(
        ("path", "root"), [("../x", None), ("./../x", None), ("x", "../x"), ("x", "a/../../b"), ("x", "/srv")]
    )
    def test_a_path_that_leads_out_of_the_marketplace_is_unusable(self, path, root):
        [listed] = listing(entry(source=path), metadata={"pluginRoot": root}).entries
        assert str(listed.problem) == "its path leads outside the marketplace’s repository."
        assert listed.problem.refusal == "Its path leads outside the marketplace’s repository."

    def test_a_ref_git_would_refuse_names_the_source_it_is_of(self):
        [listed] = listing(entry(source={"source": "github", "repo": "owner/repo", "ref": "a..b"})).entries
        assert str(refusal(listed.source, MARKETPLACE, PlatformAddresses.connected())) == (
            "Not found. DAIV can’t read github.com/owner/repo, where this plugin lives."
        )

    def test_a_credential_in_its_url_is_refused(self):
        [listed] = listing(entry(source={"source": "url", "url": "https://token@git.example.com/p.git"})).entries
        assert refusal(listed.source, MARKETPLACE, PlatformAddresses.connected()).code == Code.URL_CREDENTIALS


def test_a_name_stands_for_the_first_entry_that_has_it():
    found = listing(entry("a", version="1"), entry("a", version="2"), entry("A"), {"source": "./x"})
    assert {name: listed.version for name, listed in found.by_name.items()} == {"a": "1", "A": ""}


class TestFormerNames:
    @pytest.mark.parametrize(
        ("renames", "led_to"),
        [
            ({"a": "b"}, "b"),
            ({"a": "x", "x": "b"}, "b"),
            ({"b": "x"}, NoEntry.UNLISTED),
            ({"a": None}, NoEntry.ENDED),
            ({"a": "x", "x": None}, NoEntry.ENDED),
            ({"a": "x"}, NoEntry.NOWHERE),
            ({"a": "a"}, NoEntry.NOWHERE),
            ({"a": "x", "x": "a"}, NoEntry.NOWHERE),
            ({"a": 1}, NoEntry.NOWHERE),
            ({"a": []}, NoEntry.NOWHERE),
            ([["a", "b"]], NoEntry.UNLISTED),
            (None, NoEntry.UNLISTED),
        ],
    )
    def test_lead_to_an_entry_an_end_or_nowhere(self, renames, led_to):
        found = listing(entry("b"), renames=renames).entry_of("a")
        assert (found if isinstance(found, NoEntry) else found.name) == led_to

    def test_a_listed_name_is_its_entry_whatever_the_renames_say(self):
        listed = listing(entry("a", source=None), entry("b"), renames={"a": "b"})
        assert listed.entry_of("a") == listed.by_name["a"]

    @pytest.mark.parametrize(
        ("fields", "removes"),
        [
            ({}, False),
            ({"forceRemoveDeletedPlugins": False}, False),
            ({"forceRemoveDeletedPlugins": True}, True),
            ({"forceRemoveDeletedPlugins": True, "renames": {}}, True),
            ({"forceRemoveDeletedPlugins": True, "renames": []}, False),
            ({"forceRemoveDeletedPlugins": True, "renames": None}, False),
        ],
    )
    def test_a_dropped_plugin_goes_only_when_asked_and_the_renames_are_readable(self, fields, removes):
        assert listing(**fields).removes(NoEntry.UNLISTED) is removes
