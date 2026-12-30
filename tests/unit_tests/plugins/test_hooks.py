from __future__ import annotations

import json
from typing import Any

import pytest
from plugins.hooks import HookMatcher, PluginHook
from plugins.manifest import MANIFEST_PATH, MARKETPLACE_PATH, ListedManifest, Manifest, PartKind
from plugins.reasons import Code
from regex import purge
from regex._main import _cache

from tests.unit_tests.plugins.helpers import SECRET, plugin_json, read, skill

DEFAULT = "hooks/hooks.json"
CATASTROPHIC = "(?:(?:(?:a?){200}){200}){200}"
VERBOSE_REPEATS = "(?x)(?:(?:a?){200#{\n}){200#{\n}"
STALLING = "(a|aa)+$"


def nested(quantifier: str, *, flags: str = "") -> str:
    """A pattern whose compiled size doubles with each level: tens of megabytes."""
    return flags + "(?:" * 16 + "a?" + f"){quantifier}" * 16


def command(text: str = "echo hi", **fields: Any) -> dict[str, Any]:
    return {"type": "command", "command": text} | fields


def group(*handlers: Any, **fields: Any) -> dict[str, Any]:
    return {"hooks": list(handlers)} | fields


def events(*handlers: Any, event: str = "SessionStart", **fields: Any) -> dict[str, Any]:
    return {event: [group(*handlers, **fields)]}


def hooks_file(content: Any) -> str:
    return json.dumps({"hooks": content})


def hooks_of(manifest: Manifest) -> list[tuple[str, str]]:
    return [(part.path, part.hook.command) for part in manifest.of_kind(PartKind.HOOKS)]


def skipped(manifest: Manifest) -> list[tuple[str, str, Code]]:
    return [(part.name, part.path, part.reason.code) for part in manifest.skipped]


class TestPlaces:
    def test_reads_the_default_file_the_manifest_and_the_entry_in_that_order(self):
        manifest = read(
            plugin_json(hooks=["./more.json", events(command("z inline"))])
            | {DEFAULT: hooks_file(events(command("b"), command("a"))), "more.json": hooks_file(events(command("c")))},
            listed=ListedManifest({"name": "hookify", "hooks": events(command("a entry"))}),
        )
        assert hooks_of(manifest) == [
            (DEFAULT, "b"),
            (DEFAULT, "a"),
            ("more.json", "c"),
            (MANIFEST_PATH, "z inline"),
            (MARKETPLACE_PATH, "a entry"),
        ]
        assert skipped(manifest) == []

    def test_an_inline_object_may_hold_a_whole_hooks_file(self):
        manifest = read(plugin_json(hooks={"description": "d", "hooks": events(command())}))
        assert hooks_of(manifest) == [(MANIFEST_PATH, "echo hi")]

    def test_a_part_keeps_every_field_through_storage(self):
        handler = command("node", args=["a b", "${CLAUDE_PLUGIN_ROOT}/x"], timeout=5, onFailure="block")
        manifest = read({DEFAULT: hooks_file(events(handler, matcher="startup|clear"))})
        [part] = manifest.parts
        assert part.name == "SessionStart"
        assert part.hook == PluginHook(
            event="SessionStart",
            command="node",
            matcher="startup|clear",
            args=("a b", "${CLAUDE_PLUGIN_ROOT}/x"),
            timeout=5,
            on_failure="block",
        )
        stored = Manifest.from_dict(json.loads(json.dumps(manifest.as_dict())))
        assert stored == manifest
        assert stored.digest == manifest.digest

    def test_a_part_without_a_hook_is_stored_as_before(self):
        manifest = read({"skills/a/SKILL.md": skill()})
        assert "hook" not in manifest.as_dict()["parts"][0]

    def test_keeps_no_character_that_can_not_be_stored(self):
        manifest = read({DEFAULT: hooks_file(events(command("a\x00b\ud800", args=["c\x00"])))})
        assert manifest.hooks == [PluginHook("SessionStart", "ab", args=("c",))]


class TestSkipped:
    @pytest.mark.parametrize(
        ("handler", "matcher", "code"),
        [
            ({"type": "http", "url": "https://example.com"}, "", Code.HOOK_TYPE),
            ({"type": "prompt", "prompt": "x"}, "", Code.HOOK_TYPE),
            (command(**{"async": True}), "", Code.HOOK_ASYNC),
            (command(asyncRewake=True), "", Code.HOOK_ASYNC),
            (command(**{"shell": "powershell"}), "", Code.HOOK_SHELL),
            (command(**{"args": [], "shell": "powershell"}), "", Code.HOOK_SHELL),
            (command(), CATASTROPHIC, Code.HOOK_MATCHER_COST),
            (command(), "a{,9}", Code.HOOK_MATCHER_COST),
            (command(), VERBOSE_REPEATS, Code.HOOK_MATCHER_COST),
            (command(), nested("+"), Code.HOOK_MATCHER_COST),
            (command(), nested("+?"), Code.HOOK_MATCHER_COST),
            (command(), nested("++"), Code.HOOK_MATCHER_COST),
            (command(), nested("(?#c)+"), Code.HOOK_MATCHER_COST),
            (command(), nested(" #\n+", flags="(?ix)"), Code.HOOK_MATCHER_COST),
            (command(), "x" * 1001, Code.HOOK_MATCHER_COST),
            (command(), "(", Code.HOOK_MATCHER),
            (command("curl ${user_config.region}"), "", Code.HOOK_SHELL_OPTION),
            (command("x", args=["${user_config.token}"]), "", Code.HOOK_SENSITIVE_OPTION),
            (command("${user_config.token}", args=[]), "", Code.HOOK_SENSITIVE_OPTION),
            (command(**{"if": "Bash(git *)"}), "", Code.HOOK_CONDITION),
        ],
    )
    def test_a_hook_daiv_does_not_run_is_one_skipped_part(self, handler, matcher, code):
        options = {"token": SECRET, "region": SECRET | {"sensitive": False}}
        files = plugin_json(userConfig=options) | {
            DEFAULT: hooks_file(events(handler, matcher=matcher) | {"Stop": []}),
            "skills/a/SKILL.md": skill(),
        }
        manifest = read(files)
        assert skipped(manifest) == [("SessionStart", DEFAULT, code)]
        assert [part.name for part in manifest.parts] == ["hookify:a"]
        assert str(manifest.skipped[0].reason)

    def test_the_other_forms_run(self):
        options = {"token": SECRET, "region": SECRET | {"sensitive": False}}
        handlers = [
            command("x", args=["${user_config.region}"]),
            command("x", **{"args": [], "shell": "bash"}),
            command(**{"shell": "bash", "async": False}),
            command("echo $CLAUDE_PLUGIN_OPTION_REGION"),
        ]
        manifest = read(plugin_json(userConfig=options, hooks=events(*handlers)))
        assert (len(manifest.hooks), skipped(manifest)) == (4, [])

    @pytest.mark.parametrize("event", ["PostToolUseFailure", "Stop"])
    def test_an_event_daiv_does_not_run_keeps_its_name_whatever_else_is_wrong(self, event):
        manifest = read({DEFAULT: hooks_file(events(command(**{"async": True}), matcher="(", event=event))})
        assert skipped(manifest) == [(event, DEFAULT, Code.HOOK_EVENT)]
        assert manifest.skipped[0].reason.params == {"event": event}
        assert str(manifest.skipped[0].reason) == f"DAIV doesn’t run {event} hooks"

    @pytest.mark.parametrize("matcher", ["Bash", "(", CATASTROPHIC])
    def test_a_prompt_hook_is_kept_without_its_matcher(self, matcher):
        manifest = read({DEFAULT: hooks_file(events(command(), matcher=matcher, event="UserPromptSubmit"))})
        assert manifest.hooks == [PluginHook("UserPromptSubmit", "echo hi")]
        assert (HookMatcher(manifest.hooks[0].matcher).matches(""), skipped(manifest)) == (True, [])

    def test_a_prompt_hook_with_a_condition_is_skipped(self):
        handler = command(**{"if": "Bash(git *)"})
        manifest = read({DEFAULT: hooks_file(events(handler, matcher="Bash", event="UserPromptSubmit"))})
        assert skipped(manifest) == [("UserPromptSubmit", DEFAULT, Code.HOOK_CONDITION)]

    @pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse"])
    def test_a_tool_hook_keeps_its_matcher_and_its_condition(self, event):
        handler = command(**{"if": " Bash(git *) "})
        manifest = read({DEFAULT: hooks_file(events(handler, matcher="Bash", event=event))})
        assert manifest.hooks == [PluginHook(event, "echo hi", matcher="Bash", condition="Bash(git *)")]
        assert skipped(manifest) == []

    def test_the_hooks_past_the_limit(self, limits):
        limits(MAX_HOOKS=2)
        manifest = read({DEFAULT: hooks_file(events(*[command(str(number)) for number in range(4)]))})
        assert [hook.command for hook in manifest.hooks] == ["0", "1"]
        assert [str(part.reason) for part in manifest.skipped] == ["A plugin may run only 2 hooks"] * 2

    @pytest.mark.parametrize(
        ("path", "kind"),
        [("skills/a/SKILL.md", PartKind.SKILL), ("commands/a.md", PartKind.COMMAND), ("agents/a.md", PartKind.AGENT)],
    )
    def test_those_of_a_frontmatter(self, path, kind):
        declared = {"SessionStart": [group(command(), command())], "Stop": [group(command())]}
        manifest = read({path: skill(hooks=json.dumps(declared))})
        assert [part.kind for part in manifest.parts] == [kind]
        assert skipped(manifest) == [
            (event, path, Code.HOOK_FRONTMATTER) for event in ("SessionStart", "SessionStart", "Stop")
        ]

    def test_a_frontmatter_that_repeats_itself_through_aliases_is_refused(self, limits):
        limits(MAX_FILES=50)
        handlers = ", ".join(["{type: command, command: x}"] * 20)
        groups = ", ".join(["*g"] * 200)
        text = f"---\ndescription: d\ng: &g {{hooks: [{handlers}]}}\nhooks: {{Stop: [{groups}]}}\n---\n"
        with pytest.raises(Exception, match="too_large"):
            read({"skills/a/SKILL.md": text})


class TestInvalidFile:
    @pytest.mark.parametrize(
        ("content", "code"),
        [
            ("{", Code.NOT_JSON),
            ("{}", Code.FIELD_MISSING),
            (hooks_file([]), Code.FIELD_OBJECT),
            (hooks_file({"SessionStart": {}}), Code.FIELD_LIST),
            (hooks_file({"SessionStart": [1]}), Code.FIELD_OBJECT),
            (hooks_file({"SessionStart": [{}]}), Code.FIELD_LIST),
            (hooks_file(events(command(), matcher=1)), Code.FIELD_STRING),
            (hooks_file(events({"command": "x"})), Code.FIELD_STRING),
            (hooks_file(events({"type": "command"})), Code.FIELD_MISSING),
            (hooks_file(events(command(args=[1]))), Code.FIELD_STRINGS),
            (hooks_file(events(command(**{"async": "yes"}))), Code.FIELD_BOOLEAN),
            (hooks_file(events(command(timeout="5"))), Code.FIELD_NUMBER),
            (hooks_file(events(command(timeout=0))), Code.FIELD_VALUE),
            (
                '{"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "x", "timeout": 1e999}]}]}}',
                Code.FIELD_VALUE,
            ),
        ],
    )
    def test_is_one_skipped_part_and_the_rest_installs(self, content, code):
        manifest = read({DEFAULT: content, "skills/a/SKILL.md": skill()})
        assert skipped(manifest) == [("", DEFAULT, code)]
        assert [part.name for part in manifest.parts] == ["repo:a"]

    def test_one_wrong_handler_makes_the_whole_file_invalid(self):
        manifest = read({DEFAULT: hooks_file(events(command(), command(timeout=-1)))})
        assert (manifest.hooks, skipped(manifest)) == ([], [("", DEFAULT, Code.FIELD_VALUE)])


class TestMatcher:
    @pytest.mark.parametrize(
        ("matcher", "matches"),
        [
            ("", True),
            ("*", True),
            ("startup", True),
            ("start", False),
            ("clear|startup", True),
            ("clear , startup", True),
            ("clear|compact", False),
            ("start.*", True),
            ("tart.p", True),
            ("^tart", False),
        ],
    )
    def test_has_claude_codes_three_forms(self, matcher, matches):
        assert HookMatcher(matcher).matches("startup") is matches

    @pytest.mark.parametrize(
        ("matcher", "name"),
        [
            (r"Bash\(?npx.*", "Bash(npx"),
            ("[(?x]", "x"),
            ("(?x) Bash | Edit", "Edit"),
            ("(((a+)+)+)+", "a"),
            (r"\p{Lu}.+", "Bash"),
            ("|".join(f"(mcp__server_{number}__.+)" for number in range(35)), "mcp__server_34__get"),
        ],
    )
    def test_keeps_a_pattern_that_is_cheap_to_compile(self, matcher, name):
        manifest = read({DEFAULT: hooks_file(events(command(), matcher=matcher, event="PreToolUse"))})
        assert ([hook.matcher for hook in manifest.hooks], skipped(manifest)) == ([matcher], [])
        assert HookMatcher(matcher).matches(name)

    def test_a_compiled_pattern_is_not_cached(self):
        purge()
        HookMatcher("a.").check()
        assert HookMatcher("a.").matches("ab")
        assert not _cache

    def test_a_pattern_that_stalls_counts_as_a_match(self, monkeypatch):
        monkeypatch.setattr(HookMatcher, "TIMEOUT_SECONDS", 0.01)
        matcher = HookMatcher(STALLING)
        matcher.check()
        assert matcher.matches("a" * 60 + "b")
