from __future__ import annotations

import json
from unittest.mock import Mock, patch

import pytest
from plugins.manifest import (
    MANIFEST_PATH,
    MARKETPLACE_PATH,
    ListedManifest,
    Manifest,
    ManifestReader,
    Part,
    PartKind,
    _Files,
)
from plugins.reasons import Code, PluginRefusedError

from tests.unit_tests.plugins.helpers import FULL_PLUGIN, plugin_json, read, skill

COMMAND = {"type": "command", "command": "echo hi"}
OPTION = {"type": "string", "title": "API key", "description": "The key"}


def refusal(files, **kwargs):
    with pytest.raises(PluginRefusedError) as raised:
        read(files, **kwargs)
    return raised.value.reason


def skipped(manifest: Manifest) -> list[tuple[str, str, str, str]]:
    return [(part.kind.value, part.name, part.path, str(part.reason)) for part in manifest.skipped]


def names(manifest: Manifest) -> list[str]:
    return [part.name for part in manifest.parts]


class TestPluginJson:
    @pytest.mark.parametrize(
        ("content", "problem"),
        [
            ("{", "it isn’t valid JSON"),
            ('{"name": NaN}', "it isn’t valid JSON"),
            ("[" * 100_000, "it isn’t valid JSON"),
            (b"\xff", "it isn’t UTF-8 text"),
            ("[]", "it must hold a JSON object"),
            ("{}", "“name” is missing"),
            ('{"name": 1}', "“name” must be a string"),
            (
                '{"name": "My Plugin"}',
                "the name “My Plugin” holds a space or a character that Claude Code doesn’t allow",
            ),
            (json.dumps({"name": "a" * 129}), "the name is longer than 128 characters"),
            ('{"name": "x", "version": 1}', "“version” must be a string"),
            ('{"name": "x", "author": "Ana"}', "“author” must be an object"),
            ('{"name": "x", "homepage": "nope"}', "“homepage” must be a URL"),
            ('{"name": "x", "keywords": [1]}', "“keywords” must be a list of strings"),
            ('{"name": "x", "commands": 1}', "“commands” must be a path or a list of paths"),
            ('{"name": "x", "commands": "docs"}', "the path docs in “commands” must start with ./"),
            ('{"name": "x", "commands": "./docs"}', "the path ./docs in “commands” doesn’t exist"),
            ('{"name": "x", "skills": "./a.md"}', "the path a.md in “skills” isn’t a directory"),
            ('{"name": "x", "agents": "./a.txt"}', "the path a.txt in “agents” isn’t a .md file"),
            ('{"name": "x", "hooks": "./a.txt"}', "the path ./a.txt in “hooks” isn’t a .json file"),
            ('{"name": "x", "commands": {"go": {}}}', "“commands.go” must set either source or content"),
            (
                '{"name": "x", "userConfig": {"a-b": {}}}',
                "the option key “a-b” may hold only letters, digits and underscores",
            ),
            ('{"name": "x", "userConfig": {"a": {"b": 1}}}', "“userConfig.a.b” isn’t a field Claude Code knows"),
            *(
                (
                    json.dumps({"name": "x", "userConfig": {"a": OPTION | {"type": "number", name: 10**400}}}),
                    f"“userConfig.a.{name}” {problem}",
                )
                for name, problem in [
                    ("min", "must be a number"),
                    ("max", "must be a number"),
                    ("default", "has a value Claude Code doesn’t accept"),
                ]
            ),
        ],
    )
    def test_refuses_it_naming_the_first_problem(self, content, problem):
        reason = refusal({MANIFEST_PATH: content, "a.md": "a", "a.txt": "a"})
        assert reason.code == Code.INVALID_MANIFEST
        assert str(reason) == f"Its plugin.json isn’t valid: {problem}."

    @pytest.mark.parametrize("path", ["../x", "/etc", "./a/../../x"])
    @pytest.mark.parametrize("field", ["commands", "skills", "hooks", "mcpServers"])
    def test_refuses_a_path_outside_the_plugin_as_unsafe_files(self, field, path):
        assert refusal(plugin_json(**{field: path})).code == Code.UNSAFE_FILES

    @pytest.mark.parametrize("name", ["", ".", "..", "a@b", "a:b", "a/b", "a\\b", "a\u202eb", "a\nb"])
    def test_refuses_a_name_claude_code_cannot_load(self, name):
        assert refusal(plugin_json(name=name)).code == Code.INVALID_MANIFEST

    def test_ignores_fields_it_does_not_know(self):
        assert read(plugin_json(novelty=1)).name == "hookify"

    def test_a_folder_without_plugin_or_parts_holds_no_plugin(self):
        assert str(refusal({"README.md": "x"}, subdirectory="plugins/nope")) == (
            "Its plugin.json isn’t valid: no plugin found at plugins/nope."
        )
        assert refusal({"README.md": "x"}).params["problem"]["code"] == Code.NO_PLUGIN

    def test_a_plugin_without_plugin_json_takes_its_folder_name(self):
        manifest = read({"skills/a/SKILL.md": skill()}, folder_name="x")
        assert (manifest.name, names(manifest)) == ("x", ["x:a"])


class TestParts:
    def test_reads_the_default_directories(self):
        manifest = read({
            "skills/one/SKILL.md": skill("One"),
            "skills/one/nested/SKILL.md": skill("Too deep"),
            "commands/two.md": "# Second\nbody",
            "commands/db/migrate.md": skill("Migrates"),
            "commands/notes.txt": "x",
        })
        assert [(part.kind, part.name, part.path, part.description) for part in manifest.parts] == [
            (PartKind.SKILL, "repo:one", "skills/one/SKILL.md", "One"),
            (PartKind.COMMAND, "repo:db:migrate", "commands/db/migrate.md", "Migrates"),
            (PartKind.COMMAND, "repo:two", "commands/two.md", "Second"),
        ]

    def test_names_a_skill_by_its_frontmatter_else_by_its_folder(self):
        manifest = read(
            plugin_json()
            | {
                "skills/writing-rules/SKILL.md": skill(name="writing-hookify-rules"),
                "skills/plain/SKILL.md": skill(),
                "skills/prefixed/SKILL.md": skill(name="hookify:own"),
            }
        )
        assert names(manifest) == ["hookify:own", "hookify:plain", "hookify:writing-hookify-rules"]

    def test_names_a_command_by_its_file_or_key_never_by_its_frontmatter(self):
        show = skill(name="show")
        assert names(read({"commands/list.md": show, "commands/db/run.md": show})) == ["repo:db:run", "repo:list"]
        declared = plugin_json(commands={"go": {"source": "./x.md"}, "now": {"content": show}})
        assert names(read(declared | {"x.md": show})) == ["hookify:go", "hookify:now"]

    def test_a_root_skill_is_the_only_one_of_a_plugin_without_a_skills_folder(self):
        assert names(read({"SKILL.md": skill()})) == ["repo:repo"]
        assert names(read({"SKILL.md": skill(), "skills/a/SKILL.md": skill()})) == ["repo:a"]

    def test_declared_skills_add_to_the_default_and_declared_commands_replace_it(self):
        files = {"skills/a/SKILL.md": skill(), "extra/b/SKILL.md": skill(), "commands/c.md": "c", "other/d.md": "d"}
        manifest = read(plugin_json(skills="./extra", commands=["./other/d.md"]) | files)
        assert names(manifest) == ["hookify:a", "hookify:b", "hookify:d"]

    def test_searches_a_repeated_path_once(self):
        files = {"extra/b/SKILL.md": skill(), "h.json": "{}"}
        with patch.object(_Files, "under", autospec=True, side_effect=_Files.under) as under:
            manifest = read(plugin_json(skills=["./extra", "./extra/"] * 100, hooks=["./h.json"] * 100) | files)
        assert [call.args[1] for call in under.call_args_list].count("extra") == 1
        assert names(manifest) == ["hookify:b"]
        assert [part.path for part in manifest.skipped] == ["h.json"]

    def test_checks_whether_to_stop_for_each_declared_path_and_each_part(self):
        files = {f"commands/{number}.md": skill() for number in range(5)}
        check = Mock()
        read(plugin_json(outputStyles=["./commands"] * 7) | files, check=check)
        assert check.call_count >= 12

    def test_reads_commands_declared_as_a_map(self):
        manifest = read(
            plugin_json(commands={"go": {"content": "Go", "description": "Goes"}, "db:run": {"source": "./x.md"}})
            | {"x.md": skill("Runs")}
        )
        assert [(part.name, part.path, part.description, part.content) for part in manifest.parts] == [
            ("hookify:db:run", "x.md", "Runs", ""),
            ("hookify:go", "", "Goes", "Go"),
        ]

    @pytest.mark.parametrize("value", ["true", "yes", "on", "1", '"TRUE"'])
    def test_reads_the_flags_in_every_form_claude_code_accepts(self, value):
        [part] = read({"commands/a.md": skill(disable_model_invocation=value, user_invocable="off")}).parts
        assert part.hidden_from_model
        assert part.hidden_from_people

    @pytest.mark.parametrize("frontmatter", ["---\n---\n", "---\n\n---\n", "---\n# note\n---\n"])
    def test_empty_frontmatter_holds_no_field(self, frontmatter):
        [part] = read({"commands/a.md": f"{frontmatter}Body\n---\n"}).parts
        assert (part.name, part.description) == ("repo:a", "Body")

    def test_appends_when_to_use_and_cuts_at_the_listing_limit(self):
        [short, long] = read({
            "commands/a.md": "---\ndescription: Does\nwhen_to_use: Always\n---\n",
            "commands/b.md": skill("x" * 2000),
        }).parts
        assert short.description == "Does - Always"
        assert len(long.description) == 1536

    def test_a_yaml_alias_bomb_adds_no_text(self):
        levels = "\n".join(f"a{n}: &a{n} [{', '.join([f'*a{n - 1}'] * 9)}]" for n in range(1, 12))
        [part] = read({"commands/a.md": f"---\na0: &a0 x\n{levels}\ndescription: *a11\n---\nBody\n"}).parts
        assert part.description == "Body"

    def test_removes_characters_the_database_cannot_hold(self):
        manifest = read({MANIFEST_PATH: '{"name": "x", "description": "a\\u0000b\\ud800c"}'})
        assert manifest.description == "abc"


class TestSkippedParts:
    def test_skips_a_part_with_a_broken_file_and_keeps_the_rest(self):
        manifest = read({
            "skills/bad/SKILL.md": "---\ndescription: [\n---\n",
            "commands/list.md": "---\n- a\n---\n",
            "commands/named.md": skill(name="a b"),
            "commands/bytes.md": b"\xff",
            "commands/good.md": skill(),
        })
        assert names(manifest) == ["repo:good"]
        assert skipped(manifest) == [
            ("skill", "bad", "skills/bad/SKILL.md", "Its frontmatter isn’t valid YAML"),
            ("command", "bytes", "commands/bytes.md", "it isn’t UTF-8 text"),
            ("command", "list", "commands/list.md", "Its frontmatter isn’t a list of fields"),
            (
                "command",
                "named",
                "commands/named.md",
                "the name “a b” holds a space or a character that Claude Code doesn’t allow",
            ),
        ]

    @pytest.mark.parametrize("name", ["!!bool maybe", '!!int ""', "!!timestamp x", f"0x{'f' * 6000}"])
    def test_a_value_yaml_cannot_convert_skips_only_its_part(self, name):
        manifest = read({"skills/bad/SKILL.md": skill(name=name), "skills/good/SKILL.md": skill()})
        assert names(manifest) == ["repo:good"]
        assert skipped(manifest) == [("skill", "bad", "skills/bad/SKILL.md", "Its frontmatter isn’t valid YAML")]

    def test_skips_a_part_whose_frontmatter_never_closes(self):
        manifest = read({"commands/a.md": "---\ndisable-model-invocation: true\nBody\n", "commands/b.md": skill()})
        assert names(manifest) == ["repo:b"]
        assert skipped(manifest) == [("command", "a", "commands/a.md", "Its frontmatter isn’t valid YAML")]

    def test_skips_a_part_whose_frontmatter_is_over_the_limit(self):
        fits = "#" * (ManifestReader.MAX_FRONTMATTER_BYTES - 1)
        manifest = read({"commands/a.md": f"---\n{fits}#\n---\n", "commands/b.md": f"---\n{fits}\n---\n"})
        assert names(manifest) == ["repo:b"]
        assert skipped(manifest) == [("command", "a", "commands/a.md", "Its frontmatter is larger than 64.0\xa0KB")]

    def test_a_skill_keeps_a_name_over_a_command_and_the_first_by_path_over_another_skill(self):
        manifest = read({
            "commands/a.md": skill(),
            "skills/y/SKILL.md": skill(name="a"),
            "skills/z/SKILL.md": skill(name="a"),
        })
        assert [(part.name, part.path) for part in manifest.parts] == [("repo:a", "skills/y/SKILL.md")]
        assert skipped(manifest) == [
            ("skill", "a", "skills/z/SKILL.md", "Another part is already named repo:a"),
            ("command", "a", "commands/a.md", "Another part is already named repo:a"),
        ]

    def test_lists_every_kind_daiv_does_not_load(self):
        manifest = read(
            plugin_json(
                hooks={"Stop": [{"hooks": [COMMAND]}]},
                channels=[{"server": "chat"}],
                experimental={"themes": "./looks"},
            )
            | {
                "hooks/hooks.json": json.dumps({"hooks": {"PostToolUseFailure": [{"hooks": [COMMAND]}]}}),
                ".mcp.json": json.dumps({
                    "mcpServers": {
                        "implicit": {"command": "x"},
                        "sse": {"type": "sse", "url": "https://example.com"},
                        "untyped": {"url": "https://example.com"},
                        "ws": {"type": "ws", "url": "wss://example.com"},
                    }
                }),
                ".lsp.json": '{"py": {}}',
                "output-styles/a.md": "a",
                "looks/a.json": "{}",
                "monitors/monitors.json": "[]",
                "workflows/a.md": "a",
                "bin/tool": "x",
            }
        )
        assert skipped(manifest) == [
            ("hooks", "Stop", MANIFEST_PATH, "DAIV doesn’t run Stop hooks"),
            ("hooks", "PostToolUseFailure", "hooks/hooks.json", "DAIV doesn’t run PostToolUseFailure hooks"),
            ("mcp_server", "implicit", ".mcp.json", "Only HTTP and SSE MCP servers are supported"),
            ("mcp_server", "untyped", ".mcp.json", "It has a URL but no type"),
            ("mcp_server", "ws", ".mcp.json", "Only HTTP and SSE MCP servers are supported"),
            ("lsp_server", "py", ".lsp.json", "DAIV doesn’t support LSP servers"),
            ("output_styles", "", "output-styles/", "DAIV doesn’t support output styles"),
            ("themes", "", "looks/", "DAIV doesn’t support themes"),
            ("monitors", "", "monitors/", "DAIV doesn’t support monitors"),
            ("workflows", "", "workflows/", "DAIV doesn’t support workflows"),
            ("channel", "chat", MANIFEST_PATH, "DAIV doesn’t support channels"),
            ("bin", "", "bin/", "DAIV doesn’t support bin/"),
        ]

    def test_a_server_in_plugin_json_replaces_the_default_files_one(self):
        manifest = read(
            plugin_json(mcpServers={"a": {"type": "http", "url": "https://example.com"}})
            | {".mcp.json": '{"a": {"command": "x"}}'}
        )
        assert skipped(manifest) == []
        assert [(part.name, part.path) for part in manifest.parts] == [("a", MANIFEST_PATH)]


class TestCaps:
    @pytest.mark.parametrize(
        "fields",
        [
            {"mcpServers": {str(number): {} for number in range(11)}},
            {"hooks": [{"Stop": [{"hooks": [COMMAND]}]}] * 11},
            {"commands": {str(number): {"content": "x"} for number in range(11)}},
        ],
    )
    def test_refuses_more_declared_parts_than_the_file_cap(self, limits, fields):
        limits(MAX_FILES=11)
        read(plugin_json(**fields))
        limits(MAX_FILES=10)
        with pytest.raises(PluginRefusedError) as refused:
            read(plugin_json(**fields))
        assert refused.value.reason.code == Code.TOO_LARGE


class TestOptions:
    @pytest.mark.parametrize("default", [" Re: ", "x" * 2000, [" a ", "b" * 2000]])
    def test_keeps_a_default_whole(self, default):
        assert read(plugin_json(userConfig={"key": OPTION | {"default": default}})).options["key"]["default"] == default

    def test_keeps_no_character_of_a_default_that_can_not_be_stored(self):
        manifest = read(plugin_json(userConfig={"key": OPTION | {"default": "a\x00b\ud800"}}))
        assert manifest.options["key"]["default"] == "ab"

    @pytest.mark.parametrize("default", ["x" * 16_385, ["x" * 16_384, "y"]])
    def test_refuses_a_default_that_is_too_long(self, default):
        assert str(refusal(plugin_json(userConfig={"key": OPTION | {"default": default}}))) == (
            "Its plugin.json isn’t valid: “userConfig.key.default” is longer than 16384 characters."
        )


class TestTokens:
    @staticmethod
    def manifest(*parts: Part) -> Manifest:
        return Manifest(name="x", parts=parts)

    @pytest.mark.parametrize(
        ("characters", "tokens"), [(3960, 1000), (300, 0), (399, 0), (400, 100), (599, 100), (600, 200)]
    )
    def test_estimates_four_characters_a_token_to_the_nearest_hundred(self, characters, tokens):
        part = Part(PartKind.SKILL, "x:a", description="d" * (characters - 3))
        hidden = Part(PartKind.SKILL, "x:b", description="d" * 5000, hidden_from_model=True)
        assert self.manifest(part).tokens == tokens
        assert self.manifest(part, hidden).tokens == tokens

    def test_counts_only_parts_the_model_is_told_about(self):
        assert not self.manifest(Part(PartKind.SKILL, "x:a", hidden_from_model=True)).lists_parts
        assert self.manifest(Part(PartKind.COMMAND, "x:a")).lists_parts


class TestManifest:
    def test_keeps_its_digest_through_json(self):
        manifest = read(FULL_PLUGIN)
        stored = Manifest.from_dict(json.loads(json.dumps(manifest.as_dict())))
        assert stored == manifest
        assert stored.digest == manifest.digest

    def test_is_labelled_by_its_version_else_by_its_commit(self):
        assert Manifest(name="x", version="1.0").label("a" * 40) == "1.0"
        assert Manifest(name="x").label("abcdef0123456789") == "abcdef012345"

    @pytest.mark.parametrize(
        ("homepage", "linked"),
        [("https://example.com", True), ("http://example.com", True), ("javascript:alert(1)", False), ("", False)],
    )
    def test_links_only_a_web_homepage(self, homepage, linked):
        assert bool(Manifest(name="x", homepage=homepage).homepage_url) is linked

    def test_leaves_out_a_homepage_too_long_to_store_whole(self):
        assert read(plugin_json(homepage=f"https://example.com/{'a' * 3000}")).homepage == ""


COMPONENTS = {
    "commands": "./extra/go.md",
    "agents": "./extra/helper.md",
    "skills": ["./more/deploy"],
    "hooks": {"Stop": [{"hooks": [COMMAND]}]},
    "outputStyles": "./styles",
    "themes": "./colors",
}
BESIDE = {
    "skills/own/SKILL.md": skill("Own"),
    "commands/list.md": skill("Lists"),
    "agents/checker.md": skill("Checks"),
    "extra/go.md": skill("Goes"),
    "extra/helper.md": skill("Helps"),
    "more/deploy/SKILL.md": skill("Deploys"),
    "styles/a.md": "x",
    "colors/a.json": "{}",
}
DEFAULTS = ["own", "list", "checker"]
ADDED = ["deploy", "go", "helper"]


def listed(is_repository_root: bool = False, **fields) -> ListedManifest:
    return ListedManifest({"name": "tools", "source": "./plugins/tools"} | fields, is_repository_root)


def short_names(manifest: Manifest) -> set[str]:
    return {part.short_name for part in manifest.parts}


class TestMarketplaceEntry:
    """The rules are Claude Code's, checked against real installs of the same plugins."""

    @pytest.mark.parametrize("strict", [{}, {"strict": True}, {"strict": False}])
    @pytest.mark.parametrize("fields", [{}, COMPONENTS])
    def test_without_a_plugin_json_the_entry_is_the_manifest(self, strict, fields):
        manifest = read(BESIDE, listed=listed(**strict, **fields))
        assert manifest.name == "tools"
        assert short_names(manifest) == {*DEFAULTS, *(ADDED if fields else [])}
        assert all(name.startswith("tools:") for name in names(manifest))

    @pytest.mark.parametrize("strict", [{}, {"strict": True}])
    def test_beside_a_plugin_json_the_parts_of_both_load(self, strict):
        manifest = read(plugin_json() | BESIDE, listed=listed(**strict, **COMPONENTS))
        assert manifest.name == "hookify"
        assert short_names(manifest) == {*DEFAULTS, *ADDED}
        assert [(kind, path) for kind, _name, path, _reason in skipped(manifest)] == [
            ("hooks", MARKETPLACE_PATH),
            ("output_styles", "styles/"),
            ("themes", "colors/"),
        ]

    @pytest.mark.parametrize(
        "field",
        [
            *({name: value} for name, value in COMPONENTS.items()),
            {"experimental": {"themes": "./colors"}},
            {"commands": []},
            {"hooks": {}},
        ],
    )
    def test_an_entry_that_is_not_strict_conflicts_by_any_part_it_names(self, field):
        reason = refusal(plugin_json() | BESIDE, listed=listed(strict=False, **field))
        assert str(reason) == (
            "Its plugin.json and its marketplace entry both list parts, and the entry doesn’t allow that."
        )

    @pytest.mark.parametrize("fields", [{}, {"commands": None}, {"mcpServers": {"a": {"command": "x"}}}])
    def test_one_that_names_none_leaves_the_plugin_json_alone(self, fields):
        manifest = read(plugin_json() | BESIDE, listed=listed(strict=False, **fields))
        assert manifest == read(plugin_json() | BESIDE)

    def test_its_workflows_and_monitors_are_skipped_and_never_conflict(self):
        monitor = {"name": "m", "command": "x", "description": "d"}
        manifest = read(
            plugin_json() | {"flows/a.js": "x"},
            listed=listed(strict=False, workflows="./flows", experimental={"monitors": [monitor]}),
        )
        assert [(part.kind, part.path) for part in manifest.skipped] == [
            (PartKind.MONITORS, MARKETPLACE_PATH),
            (PartKind.WORKFLOWS, "flows/"),
        ]

    def test_its_servers_options_and_channels_count_only_without_a_plugin_json(self):
        entry = listed(
            mcpServers={
                "docs": {
                    "type": "http",
                    "url": "https://mcp.example.com",
                    "headers": {"Authorization": "Bearer ${user_config.key}"},
                },
                "local": {"command": "x"},
            },
            lspServers={"py": {"command": "pyright", "extensionToLanguage": {".py": "python"}}},
            userConfig={"key": OPTION},
            channels=[{"server": "docs"}],
        )
        beside = read(plugin_json(), listed=entry)
        assert (beside.parts, beside.skipped, beside.options) == ((), (), {})

        alone = read({"README.md": "x"}, listed=entry)
        [docs] = alone.parts
        assert (docs.name, docs.path) == ("docs", MARKETPLACE_PATH)
        assert docs.server.headers == {"Authorization": "Bearer ${user_config.key}"}
        assert list(alone.options) == ["key"]
        assert [(part.kind, part.name, part.path) for part in alone.skipped] == [
            (PartKind.MCP_SERVER, "local", MARKETPLACE_PATH),
            (PartKind.LSP_SERVER, "py", MARKETPLACE_PATH),
            (PartKind.CHANNEL, "docs", MARKETPLACE_PATH),
        ]

    @pytest.mark.parametrize(
        ("servers", "parts", "left_out"),
        [
            ("./servers.json", [("docs", "servers.json")], []),
            ("./local.mcpb", [], [("local.mcpb", Code.MCP_TRANSPORT)]),
            ("https://example.com/a.mcpb", [], [("https://example.com/a.mcpb", Code.MCP_TRANSPORT)]),
            ("https://example.com/servers.json", [], [("https://example.com/servers.json", Code.ENTRY_PATH)]),
        ],
    )
    def test_its_servers_may_be_in_a_file_or_a_bundle(self, servers, parts, left_out):
        files = {
            "servers.json": json.dumps({"docs": {"type": "http", "url": "https://mcp.example.com"}}),
            "local.mcpb": "x",
        }
        manifest = read(files, listed=listed(mcpServers=servers))
        assert [(part.name, part.path) for part in manifest.parts] == parts
        assert [(part.path, part.reason.code) for part in manifest.skipped] == left_out

    @pytest.mark.parametrize(
        "own", [{}, plugin_json(), plugin_json(commands={"list": {"source": "./commands/list.md"}})]
    )
    def test_a_command_it_describes_that_the_plugin_has_too_is_one_part(self, own):
        said = listed(commands={"list": {"source": "./commands/list.md", "description": "Said"}})
        manifest = read(own | {"commands/list.md": skill("Own")}, listed=said)
        assert [(part.short_name, part.description) for part in manifest.parts] == [("list", "Said")]
        assert manifest.skipped == ()

    @pytest.mark.parametrize("own", [{}, plugin_json()])
    @pytest.mark.parametrize(
        "commands",
        ["./commands/ops/list.md", "./commands/ops", {"other": {"source": "./commands/ops/list.md"}}],
        ids=["file", "folder", "renamed"],
    )
    def test_a_nested_file_the_plugin_has_too_keeps_its_name(self, own, commands):
        files = {"commands/ops/list.md": skill(), "agents/review/security.md": skill()}
        manifest = read(own | files, listed=listed(commands=commands, agents="./agents/review/security.md"))
        assert short_names(manifest) == {"ops:list", "review:security"}
        assert manifest.skipped == ()

    @pytest.mark.parametrize(
        ("own", "path"),
        [({}, "monitors/"), (plugin_json(experimental={"monitors": "./monitors/all.json"}), "monitors/all.json")],
    )
    def test_monitors_the_plugin_has_too_are_skipped_once(self, own, path):
        said = listed(experimental={"monitors": f"./{path}"})
        manifest = read(own | {"monitors/all.json": "[]"}, listed=said)
        assert [(part.kind, part.path) for part in manifest.skipped] == [(PartKind.MONITORS, path)]

    def test_only_a_path_of_the_plugin_json_replaces_a_default_folder(self):
        files = plugin_json(commands="./extra/go.md") | BESIDE
        assert "list" not in short_names(read(files, listed=listed(agents="./extra/helper.md")))
        assert {"list", "go"} <= short_names(read(plugin_json() | BESIDE, listed=listed(commands="./extra/go.md")))

    @pytest.mark.parametrize("manifest", [{}, plugin_json(skills="./declared")])
    def test_at_the_repositorys_root_its_skills_replace_the_others(self, manifest):
        files = manifest | BESIDE | {"declared/d/SKILL.md": skill()}
        only = read(files, listed=listed(is_repository_root=True, skills=["./more/deploy"]))
        assert {part.short_name for part in only.of_kind(PartKind.SKILL)} == {"deploy"}

        for skills in ([], ["./gone"]):
            manifest = read(files, listed=listed(is_repository_root=True, skills=skills))
            assert "own" in short_names(manifest)

    @pytest.mark.parametrize(
        ("field", "path"),
        [
            ({"commands": "./gone.md"}, "gone.md"),
            ({"commands": {"go": {"source": "./styles"}}}, "styles"),
            ({"agents": "./agents"}, "agents"),
            ({"skills": ["./extra/go.md"]}, "extra/go.md"),
            ({"hooks": "./extra/go.md"}, "extra/go.md"),
            ({"outputStyles": "./gone"}, "gone"),
            ({"experimental": {"monitors": "./gone.json"}}, "gone.json"),
        ],
    )
    @pytest.mark.parametrize("manifest", [{}, plugin_json()])
    def test_a_path_that_leads_to_no_such_part_is_skipped(self, manifest, field, path):
        found = read(manifest | BESIDE, listed=listed(**field))
        reason = "Its marketplace entry names this path, which is missing or of the wrong kind"
        assert [(shown, text) for _kind, _name, shown, text in skipped(found)] == [(path, reason)]
        assert short_names(found) == set(DEFAULTS)

    @pytest.mark.parametrize("path", ["../x.md", "/etc/x.md"])
    def test_a_path_that_leads_out_refuses_the_plugin(self, path):
        assert refusal(BESIDE, listed=listed(commands={"go": {"source": path}})).code == Code.UNSAFE_FILES

    def test_a_command_it_holds_keeps_its_text(self):
        commands = {"db:run": {"content": "Runs $ARGUMENTS", "description": "Runs it"}}
        [part] = read(plugin_json(), listed=listed(commands=commands)).parts
        assert (part.name, part.path, part.file) == ("hookify:db:run", MARKETPLACE_PATH, "")
        assert (part.content, part.description) == ("Runs $ARGUMENTS", "Runs it")

    def test_its_text_wins_and_its_version_fills_a_gap(self):
        own = {"description": "Own", "author": {"name": "Ana"}, "homepage": "https://example.com/own"}
        said = {"description": "Said", "author": {"name": "Rui"}, "homepage": "https://example.com/said"}
        for strict in (True, False):
            shown = read(plugin_json(version="1.0", **own), listed=listed(strict=strict, version="2.0", **said))
            assert (shown.description, shown.author, shown.homepage) == ("Said", "Rui", "https://example.com/said")
            assert shown.version == "1.0"
        kept = read(plugin_json(**own), listed=listed(version="2.0"))
        assert (kept.description, kept.author, kept.homepage) == ("Own", "Ana", "https://example.com/own")
        assert kept.version == "2.0"
        assert read(plugin_json(), listed=listed()).label("0123456789abcdef") == "0123456789ab"

    def test_a_folder_without_parts_is_still_its_plugin(self):
        assert read({"README.md": "x"}, listed=listed()).parts == ()
