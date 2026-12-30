"""Behaviour of the ``agentPicker`` component in ``automation/js/agent-picker.js``, driven under node: what it submits,
what its trigger and rows name, and what the search finds."""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

AGENT_PICKER_JS = DAIV_DIR / "automation" / "static" / "automation" / "js" / "agent-picker.js"

pytestmark = requires_node

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { src, config, options, catalog, defaults, body } = JSON.parse(readFileSync(0, "utf8"));
const components = {};
const fetched = [];
const announced = [];
const sandbox = {
  AbortController,
  console: { error: () => {} },
  CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init && init.detail; } },
  dispatchEvent: (event) => announced.push(event.detail),
  matchMedia: () => ({ matches: true }),
  surfaceGroup: { join: () => () => {} },
  document: { addEventListener: (name, cb) => cb() },
  // `catalog` and each repository's default: a value, or null for a request that fails.
  fetch: async (url) => {
    fetched.push(url);
    const [path, query] = url.split("?repo=");
    const models = sandbox.catalog && { catalog: sandbox.catalog };
    const answer = path === "/models" ? models : defaults[decodeURIComponent(query)];
    return { ok: Boolean(answer), status: answer ? 200 : 503, json: async () => answer };
  },
  catalog,
};
sandbox.window = sandbox;
sandbox.Alpine = { data: (name, factory) => (components[name] = factory) };
vm.createContext(sandbox);
vm.runInContext(readFileSync(src, "utf8"), sandbox);

const focused = [];
const element = (name) => ({ focus: () => focused.push(name), scrollIntoView: () => {} });
const build = () => {
  const picker = components.agentPicker(config, options);
  picker.dispatched = [];
  picker.$dispatch = (name, detail) => picker.dispatched.push([name, detail]);
  picker.$nextTick = (cb) => cb();
  picker.$refs = { trigger: element("trigger"), menu: element("menu"), search: element("search") };
  picker.form = {
    addEventListener: (type, handler, { signal }) => (picker.form.submit = (event) => signal.aborted || handler(event)),
  };
  picker.$root = { closest: () => picker.form };
  picker.init();
  return picker;
};
const settled = () => new Promise((resolve) => setTimeout(resolve));
const picker = build();
// What a person reads: each group's heading or message, then its rows.
const list = () => picker.groups.map(({ label, note, warning, loading, rows }) => [
  label || note || warning || (loading ? "loading" : ""),
  rows.map((row) => [row.org, row.name].filter(Boolean).join("")),
]);
const search = (text) => { picker.query = text; picker.search(); };
const submit = () => {
  const event = { stopped: false, preventDefault() {}, stopImmediatePropagation() { this.stopped = true; } };
  picker.form.submit?.(event);
  return event.stopped;
};
const scope = { picker, build, settled, list, search, submit, fetched, announced, focused, sandbox };
const main = new Function(...Object.keys(scope), `return (async () => { ${body} })()`);
process.stdout.write(JSON.stringify(await main(...Object.values(scope))));
"""

SITE = {"source": "site", "model": "anthropic:claude-sonnet-5-5", "provider": "Anthropic", "thinking_level": "medium"}
SHOP = {"source": "repository", "model": "openrouter:z-ai/glm-5.4", "provider": "OpenRouter", "thinking_level": "high"}
NONE = {"source": "", "model": "", "provider": "", "thinking_level": ""}
EACH = {"source": "each", "model": "", "provider": "", "thinking_level": ""}
USE = {"source": "use", "model": "anthropic:claude-sonnet-5-5", "provider": "Anthropic", "thinking_level": "medium"}

CATALOG = {
    "anthropic": {
        "models": ["claude-3-haiku-20240307", "claude-opus-4-1-20250805", "claude-opus-5-5", "claude-sonnet-5-5"],
        "error": None,
    },
    "openrouter": {
        "models": [
            "z-ai/glm-5.4",
            "moonshotai/kimi-k2",
            "moonshotai/kimi-k3.1-pro",
            "anthropic/claude-opus-4",
            "anthropic/claude-opus-5.5",
            "qwen/qwen3.8-27b",
            "qwen/qwen3.8-max",
        ],
        "error": None,
    },
}
LEVELS = [["minimal", "Minimal"], ["low", "Low"], ["medium", "Medium"], ["high", "High"], ["xhigh", "Extra high"]]


def drive(body: str, *, options: dict | None = None, catalog: Any = CATALOG, defaults: dict | None = None, **config):
    """Run ``body`` against a picker on the site's default, and return what it returns."""
    default = {"usable": True, "name": "", "label": "", **config.pop("default", SITE)}
    payload = {
        "src": str(AGENT_PICKER_JS),
        "config": {
            "catalogUrl": "/models",
            "defaultUrl": "/default",
            "providers": [{"slug": "anthropic", "label": "Anthropic"}, {"slug": "openrouter", "label": "OpenRouter"}],
            "model": "",
            "modelProvider": "",
            "thinkingLevel": "",
            "stale": False,
            "default": default,
            "account": None,
            "levelVaries": False,
            "required": default["source"] != "use",
            "recent": ["openrouter:z-ai/glm-5.4", "anthropic:claude-opus-5-5"],
            "levels": LEVELS,
            **config,
        },
        "options": options or {},
        "catalog": catalog,
        "defaults": {repo: {"usable": True, **found} for repo, found in (defaults or {}).items()},
        "body": body,
    }
    return run_node(HARNESS, payload)


# ---------- The default ----------


def test_an_untouched_picker_submits_nothing_and_names_what_will_run():
    out = drive("return [picker.spec, picker.effort, picker.name, picker.level, picker.triggerLabel]")

    assert out == ["", "", "claude-sonnet-5-5", "medium", "Model, claude-sonnet-5-5, Medium effort"]


@pytest.mark.parametrize(
    ("config", "row", "trigger"),
    [
        ({}, ["Site default", "claude-sonnet-5-5", "Set by your admin"], "claude-sonnet-5-5"),
        ({"default": EACH}, ["Each repository’s default", "", ""], "Per repository"),
        (
            {"account": {**SITE, "source": "account", "model": "openrouter:z-ai/glm-5.4", "usable": True}},
            ["Account default", "glm-5.4", ""],
            "glm-5.4",
        ),
        ({"default": USE}, ["Use default", "claude-sonnet-5-5", ""], "claude-sonnet-5-5"),
        ({"default": {**USE, "model": "", "name": "Run's model"}}, ["Use default", "Run's model", ""], "Run's model"),
        (
            {"default": {**USE, "model": "", "name": "Repository or site", "label": "Repository or site default"}},
            ["Use default", "Repository or site", ""],
            "Repository or site default",
        ),
        ({"default": {**USE, "model": ""}}, ["Use default", "", ""], "Pick a model"),
        (
            {"default": {**USE, "name": "The file’s", "option": "Use the file’s model"}},
            ["Use the file’s model", "", ""],
            "The file’s",
        ),
    ],
    ids=[
        "site",
        "each-repository",
        "account",
        "a-setting",
        "the-run-s-model",
        "a-service-account",
        "nothing-serves",
        "an-option-of-its-own",
    ],
)
def test_the_first_row_says_where_the_default_comes_from(config, row, trigger):
    out = drive(
        "const row = picker.defaultRow; return [[row.name, row.aside, row.title], picker.name, row.picked]", **config
    )

    assert out == [row, trigger, True]


def test_with_no_default_there_is_no_first_row():
    assert drive("return [picker.defaultRow, picker.name]", default=NONE) == [None, "Pick a model"]


FOLLOW = "picker.follow(config_repos); await settled(); const row = picker.defaultRow; "


def follow(repos: list[str], **config):
    rows = [{"repo_id": repo, "ref": "main"} for repo in repos]
    body = FOLLOW.replace("config_repos", str(rows).replace("'", '"'))
    return drive(body + "return [row.name, row.aside, row.title, picker.name, picker.level]", **config)


def test_one_repository_names_its_own_default():
    out = follow(["acme/shop"], defaults={"acme/shop": SHOP})

    assert out == ["Repository default", "glm-5.4", "Set in acme/shop’s .daiv.yml", "glm-5.4", "high"]


def test_one_repository_on_two_branches_still_has_one_default():
    assert follow(["acme/shop", "acme/shop"], defaults={"acme/shop": SHOP})[0] == "Repository default"


def test_several_repositories_name_no_model_or_level():
    assert follow(["acme/shop", "acme/docs"]) == ["Each repository’s default", "", "", "Per repository", ""]


def test_a_repository_that_cannot_be_checked_names_no_model_or_level():
    assert follow(["acme/shop"]) == ["Repository default", "", "", "Repository default", ""]


def test_an_account_s_model_and_level_each_come_ahead_of_the_repository_s():
    account = {"source": "", "model": "", "provider": "", "thinking_level": "low", "usable": True}

    out = follow(["acme/shop"], defaults={"acme/shop": SHOP}, account=account)

    assert (out[0], out[3], out[4]) == ("Repository default", "glm-5.4", "low")


def test_the_last_default_stays_while_the_next_repository_is_checked():
    out = drive(
        """
        picker.follow([{ repo_id: "acme/shop" }]);
        const during = [picker.name, picker.checking, submit()];
        await settled();
        return [during, [picker.name, picker.checking]];
        """,
        defaults={"acme/shop": SHOP},
    )

    assert out == [["claude-sonnet-5-5", True, False], ["glm-5.4", False]]


def test_a_slow_answer_for_the_previous_repository_is_dropped():
    out = drive(
        """
        const answer = sandbox.fetch;
        let release;
        const gate = new Promise((resolve) => (release = resolve));
        sandbox.fetch = async (url) => { if (url.includes("shop")) await gate; return answer(url); };
        picker.follow([{ repo_id: "acme/shop" }]);
        picker.follow([{ repo_id: "acme/docs" }]);
        await settled();
        release();
        await settled();
        return [picker.name, picker.repo];
        """,
        defaults={"acme/shop": SHOP, "acme/docs": SITE},
    )

    assert out == ["claude-sonnet-5-5", "acme/docs"]


def test_a_repository_is_asked_once_and_again_only_after_a_failure():
    out = drive(
        """
        for (const repo of ["acme/shop", "acme/down", "acme/shop", "acme/down"]) {
          picker.follow([{ repo_id: repo }]);
          await settled();
        }
        return fetched;
        """,
        defaults={"acme/shop": SHOP},
    )

    assert out == ["/default?repo=acme%2Fshop", "/default?repo=acme%2Fdown", "/default?repo=acme%2Fdown"]


def test_a_picked_model_and_level_stay_when_the_repository_changes():
    out = drive(
        """
        picker.setSelection("anthropic:claude-opus-5-5", "low");
        picker.follow([{ repo_id: "acme/shop" }]);
        await settled();
        return [picker.spec, picker.effort, picker.name, picker.level];
        """,
        defaults={"acme/shop": SHOP},
    )

    assert out == ["anthropic:claude-opus-5-5", "low", "claude-opus-5-5", "low"]


# ---------- Unavailable and missing models ----------


def test_a_stored_model_no_run_can_use_is_amber_until_another_is_picked():
    out = drive(
        """
        const before = [picker.isUnavailable, picker.notice, list()[0][1]];
        picker.pick({ spec: "openrouter:z-ai/glm-5.4" });
        return [before, picker.isUnavailable, picker.notice];
        """,
        model="anthropic:claude-opus-5-5",
        stale=True,
    )

    assert out == [
        [True, "claude-opus-5-5 on Anthropic is no longer available. Pick another.", ["Site default", "z-ai/glm-5.4"]],
        False,
        "",
    ]


def test_a_repository_s_model_no_run_can_use_is_amber_until_another_is_picked():
    out = drive(
        """
        picker.follow([{ repo_id: "acme/shop" }]);
        await settled();
        const before = [picker.isUnavailable, picker.notice];
        picker.setSelection("anthropic:claude-opus-5-5", "");
        return [before, picker.isUnavailable];
        """,
        defaults={"acme/shop": {**SHOP, "usable": False}},
    )

    assert out == [[True, "acme/shop uses glm-5.4 on OpenRouter, which is not available. Pick another."], False]


@pytest.mark.parametrize(
    ("model", "notice"),
    [
        ("opnrouter:z-ai/glm-5.4", "acme/shop uses glm-5.4 on opnrouter, which is not available. Pick another."),
        ("glm-5.4", "acme/shop uses glm-5.4, which is not available. Pick another."),
    ],
    ids=["an-unknown-provider", "no-provider"],
)
def test_the_notice_names_the_provider_the_repository_wrote_or_none(model, notice):
    out = drive(
        "picker.follow([{ repo_id: 'acme/shop' }]); await settled(); return picker.notice",
        defaults={"acme/shop": {**SHOP, "model": model, "provider": "", "usable": False}},
    )

    assert out == notice


def test_a_picker_taken_off_the_page_no_longer_holds_its_form_back():
    assert drive("picker.destroy(); return [picker.needsPick, submit()]", default=NONE) == [True, False]


def test_sending_with_no_model_opens_the_menu_and_is_held_back():
    out = drive(
        """
        const held = [submit(), picker.open, picker.notice];
        picker.pick({ spec: "openrouter:z-ai/glm-5.4" });
        return [held, submit(), picker.notice];
        """,
        default=NONE,
    )

    assert out == [[True, True, "Pick a model first. This site has no default."], False, ""]


@pytest.mark.parametrize("default", [SITE, EACH, {**USE, "model": ""}], ids=["site", "each-repository", "a-setting"])
def test_a_form_the_default_can_serve_is_sent(default):
    assert drive("return submit()", default=default) is False


# ---------- The short list and the full list ----------


def test_the_short_list_needs_no_catalog():
    out = drive("picker.show(); await settled(); return [list(), picker.canShorten]", catalog=None)

    assert out == [[["", ["Site default", "z-ai/glm-5.4", "claude-opus-5-5"]]], True]


def test_the_short_list_holds_four_recent_models_without_the_default_s():
    recent = [f"openrouter:org/m{i}" for i in range(4)]

    out = drive("return list()[0][1]", recent=[SITE["model"], *recent])

    assert out == ["Site default", "org/m0", "org/m1", "org/m2", "org/m3"]


def test_a_picked_model_the_short_list_lacks_comes_right_after_the_default():
    out = drive("return list()[0][1]", model="openrouter:qwen/qwen3.8-max")

    assert out == ["Site default", "qwen/qwen3.8-max", "z-ai/glm-5.4", "claude-opus-5-5"]


@pytest.mark.parametrize(
    "config",
    [{"recent": []}, {"catalog": {**CATALOG, "openrouter": {"models": ["z-ai/glm-5.4"], "error": None}}}],
    ids=["no-recent-model", "a-small-catalog"],
)
def test_the_menu_opens_on_the_full_list_when_a_short_one_would_not_help(config):
    out = drive("picker.show(); await settled(); return [list().map(([label]) => label), picker.canShorten]", **config)

    assert out == [["", "Anthropic", "OpenRouter"], False]


def test_the_full_list_sorts_by_organisation_then_newest_version():
    out = drive("picker.show(); await settled(); picker.toggleAll(); return list()")

    assert out == [
        ["", ["Site default"]],
        ["Anthropic", ["claude-opus-5-5", "claude-sonnet-5-5", "claude-opus-4-1-20250805", "claude-3-haiku-20240307"]],
        [
            "OpenRouter",
            [
                "anthropic/claude-opus-5.5",
                "anthropic/claude-opus-4",
                "moonshotai/kimi-k3.1-pro",
                "moonshotai/kimi-k2",
                "qwen/qwen3.8-27b",
                "qwen/qwen3.8-max",
                "z-ai/glm-5.4",
            ],
        ],
    ]


def test_a_setting_that_can_go_without_a_model_offers_off_after_its_default():
    out = drive(
        """
        picker.show();
        await settled();
        const short = list()[0][1];
        picker.toggleAll();
        const full = list()[0];
        picker.pick(picker.rows[1]);
        const row = ({ name, picked }) => [name, picked];
        return [short, full, picker.spec, picker.name, picker.triggerLabel, picker.rows.slice(0, 2).map(row)];
        """,
        default={**USE, "thinking_level": ""},
        off={"spec": "off", "name": "Off"},
    )

    recent = ["z-ai/glm-5.4", "claude-opus-5-5"]
    assert out[:2] == [["Use default", "Off", *recent], ["", ["Use default", "Off"]]]
    assert out[2:5] == ["off", "Off", "Model, Off"]
    assert out[5] == [["Use default", False], ["Off", True]]


def test_opening_again_goes_back_to_the_short_list():
    out = drive(
        "picker.show(); await settled(); picker.toggleAll(); search('opus'); picker.hide(); picker.show();return list()"
    )

    assert out == [["", ["Site default", "z-ai/glm-5.4", "claude-opus-5-5"]]]


@pytest.mark.parametrize(("default", "tagged"), [(SITE, ["claude-sonnet-5-5"]), (USE, [])], ids=["a-run", "a-setting"])
def test_the_default_s_model_is_tagged_in_the_full_list_of_a_run(default, tagged):
    out = drive(
        "picker.show(); await settled(); picker.toggleAll();"
        "return picker.rows.filter((row) => row.isDefault).map((row) => row.name)",
        default=default,
    )

    assert out == tagged


# ---------- A catalog that fails ----------


def test_one_failing_provider_says_so_and_try_again_fetches_it():
    broken = {**CATALOG, "anthropic": {"models": [], "error": "Request timed out"}}

    out = drive(
        """
        picker.show(); await settled(); picker.toggleAll();
        const before = list().slice(0, 2);
        sandbox.catalog = { ...sandbox.catalog, anthropic: { models: ["claude-opus-5-5"], error: null } };
        picker.load({ again: true });
        const during = list()[1];
        await settled();
        return [before, during, list()[1]];
        """,
        catalog=broken,
    )

    assert out == [[["", ["Site default"]], ["Anthropic", []]], ["Anthropic", []], ["Anthropic", ["claude-opus-5-5"]]]


def test_a_failing_provider_is_named_not_its_slug_or_reason():
    broken = {**CATALOG, "anthropic": {"models": [], "error": "API key not configured"}}

    out = drive("picker.show(); await settled(); picker.toggleAll(); return picker.groups[1].warning", catalog=broken)

    assert out == "Couldn’t load Anthropic’s models."


def test_a_failed_catalog_leaves_the_short_list_and_is_fetched_again_on_the_next_opening():
    out = drive(
        """
        picker.show(); await settled();
        const short = list();
        picker.toggleAll();
        const full = list();
        picker.hide(); picker.show(); await settled();
        return [short, full, fetched.length];
        """,
        catalog=None,
    )

    assert out == [
        [["", ["Site default", "z-ai/glm-5.4", "claude-opus-5-5"]]],
        [["", ["Site default"]], ["Couldn’t load the models.", []]],
        2,
    ]


def test_pickers_on_one_page_share_the_catalog():
    out = drive(
        "picker.show(); const other = build(); other.show(); await settled(); return [fetched, other.models.length]"
    )

    assert out == [["/models"], 11]


# ---------- Search ----------


def found(text: str, then: str = "", **config):
    return drive(f"picker.show(); await settled(); search({text!r}); {then} return [list(), picker.active]", **config)


def test_every_typed_word_must_match_whatever_the_case_and_punctuation():
    groups, active = found("OPUS 5.5")

    assert groups == [["Recent", ["claude-opus-5-5"]], ["OpenRouter", ["anthropic/claude-opus-5.5"]]]
    assert active == 0


def test_a_provider_s_name_finds_its_models():
    groups, _ = found("anthropic haiku")

    assert groups == [["Anthropic", ["claude-3-haiku-20240307"]]]


def test_enter_picks_the_first_result_and_never_the_typed_text():
    assert drive(
        "picker.show(); await settled(); search('kimi'); picker.pickActive(); return [picker.spec, picker.open]"
    ) == ["openrouter:moonshotai/kimi-k3.1-pro", False]
    assert drive(
        "picker.show(); await settled(); search('nope'); picker.pickActive(); return [picker.spec, picker.open]"
    ) == ["", True]


def test_models_with_the_words_side_by_side_come_first():
    catalog = {"anthropic": {"models": ["claude-opus-9-fast-5-5", "claude-opus-5-5"], "error": None}}

    groups, _ = found("opus 5", catalog=catalog, recent=[])

    assert groups == [["Anthropic", ["claude-opus-5-5", "claude-opus-9-fast-5-5"]]]


def test_the_last_row_takes_the_typed_text_as_an_exact_name_on_a_provider_the_person_picks():
    out = drive(
        """
        picker.show(); await settled(); search("opus");
        const last = picker.rows.at(-1);
        picker.pick(last);
        const asked = [list(), picker.active, picker.open];
        picker.pick(picker.rows[1]);
        return [last.name, asked, picker.spec, picker.open];
        """
    )

    assert out == [
        "Use “opus” as an exact name",
        [[["Use “opus” on:", ["Anthropic", "OpenRouter"]]], -1, True],
        "openrouter:opus",
        False,
    ]


@pytest.mark.parametrize("text", ["claude-opus-4", "anthropic/claude-opus-4", "openrouter:anthropic/claude-opus-4"])
def test_an_exact_name_that_exists_is_not_offered_again(text):
    groups, _ = found(text)

    assert not any("exact name" in row for _, rows in groups for row in rows)


def test_a_search_that_finds_nothing_lists_the_providers():
    assert found("opus-9") == [
        [["No model matches “opus-9”. Use it as an exact name on:", ["Anthropic", "OpenRouter"]]],
        -1,
    ]


def test_text_with_a_space_is_never_offered_as_a_name():
    assert found("opus 9") == [[["No model matches “opus 9”.", []]], -1]


def test_a_typed_provider_picks_the_name_at_once():
    out = drive(
        "picker.show(); await settled(); search('openrouter:x/new'); picker.pick(picker.rows[0]); return picker.spec"
    )

    assert out == "openrouter:x/new"


def test_the_only_provider_takes_the_name_at_once():
    out = drive(
        "picker.show(); await settled(); search('new-model'); picker.pick(picker.rows[0]); return picker.spec",
        providers=[{"slug": "vllm", "label": "Local"}],
        catalog={"vllm": {"models": ["qwen3.8-27b"], "error": None}},
        recent=[],
    )

    assert out == "vllm:new-model"


def test_a_search_still_finds_recent_models_when_the_catalog_fails():
    groups, active = found("opus", catalog=None)

    assert groups == [
        ["Recent", ["claude-opus-5-5"]],
        ["", ["Use “opus” as an exact name"]],
        ["Couldn’t load the models.", []],
    ]
    assert active == 0


def test_a_search_typed_before_the_catalog_arrives_highlights_its_first_result():
    out = drive(
        """
        picker.show(); search("kimi");
        const waiting = [list(), picker.active];
        await settled();
        return [waiting, picker.rows[picker.active].name];
        """
    )

    assert out == [[[["loading", []]], -1], "kimi-k3.1-pro"]


def test_the_arrows_wrap_around_the_list():
    out = drive(
        """
        picker.show(); await settled();
        const seen = [picker.active];
        for (const step of [-1, 1, 1]) { picker.move(step); seen.push(picker.active); }
        search("nope"); picker.move(-1); seen.push(picker.active);
        return seen;
        """
    )

    assert out == [0, 2, 0, 1, 1]


# ---------- Picking and closing ----------


def test_picking_closes_the_menu_hands_focus_back_and_keeps_the_level():
    out = drive(
        """
        picker.effort = "high";
        picker.show();
        picker.pick({ spec: "openrouter:z-ai/glm-5.4" });
        const picked = [picker.spec, picker.effort, picker.open, focused.at(-1)];
        picker.show();
        picker.pick(picker.defaultRow);
        return [picked, picker.spec, picker.effort];
        """
    )

    assert out == [["openrouter:z-ai/glm-5.4", "high", False, "trigger"], "", "high"]


def test_a_click_outside_leaves_focus_where_the_person_clicked():
    assert drive("picker.show(); picker.close(); return [picker.open, focused]") == [False, ["search"]]


def test_closing_sends_the_pick_once_to_a_page_that_asks_for_it():
    out = drive(
        """
        picker.show(); picker.effort = "high";
        picker.pick({ spec: "openrouter:z-ai/glm-5.4" });
        picker.close();
        return picker.dispatched;
        """,
        options={"closedEvent": "agent-picker-closed"},
    )

    assert out == [["agent-picker-closed", {"model": "openrouter:z-ai/glm-5.4", "thinking_level": "high"}]]


def test_the_page_hears_the_pick_and_what_the_trigger_shows():
    out = drive("picker.announce(); picker.effort = 'xhigh'; picker.announce(); return announced")

    assert out == [
        {"model": "", "thinking_level": "", "label": "claude-sonnet-5-5", "level": "Medium"},
        {"model": "", "thinking_level": "xhigh", "label": "claude-sonnet-5-5", "level": "Extra high"},
    ]


# ---------- The level ----------


@pytest.mark.parametrize(
    ("in_chat", "untouched", "picked"),
    [(True, "medium", "high"), (False, "", "high")],
    ids=["in-the-chat", "elsewhere"],
)
def test_the_default_s_level_is_checked_only_in_the_chat(in_chat, untouched, picked):
    out = drive(
        "const before = picker.checkedLevel; picker.effort = 'high'; return [before, picker.checkedLevel]",
        options={"inChat": in_chat},
    )

    assert out == [untouched, picked]


@pytest.mark.parametrize(
    ("config", "text"),
    [
        ({}, "Default: Medium"),
        ({"default": EACH}, "Default: per repository"),
        ({"default": {**USE, "thinking_level": ""}, "levelVaries": True}, "Default: per repository"),
        ({"default": {**SITE, "thinking_level": ""}}, ""),
    ],
    ids=["a-level", "each-repository", "a-service-account", "no-level"],
)
def test_the_level_s_default_is_named_beside_its_label(config, text):
    assert drive("return picker.defaultLevelText", **config) == text


def test_the_arrows_move_the_level_and_focus_from_the_checked_one():
    out = drive(
        """
        const focusedLevels = [];
        const radios = picker.levels.map(([level]) => ({ focus: () => focusedLevels.push(level) }));
        const group = { currentTarget: { querySelectorAll: () => radios } };
        const seen = [];
        for (const step of [1, 1, 1, -1]) { picker.moveLevel(step, group); seen.push(picker.effort); }
        return [seen, focusedLevels];
        """,
        options={"inChat": True},
    )

    moves = ["high", "xhigh", "minimal", "xhigh"]
    assert out == [moves, moves]


def test_off_is_a_level_where_the_field_allows_it():
    out = drive("picker.effort = 'off'; return picker.triggerLabel", levels=[["off", "Off"], *LEVELS], default=USE)

    assert out == "Model, claude-sonnet-5-5, Off effort"


def test_the_search_box_counts_the_models_in_the_pages_number_format():
    catalog = {
        "anthropic": {"models": [f"claude-{i}" for i in range(1500)], "error": None},
        "openrouter": {"models": [], "error": None},
    }

    assert drive("picker.show(); await settled(); return picker.searchPlaceholder", catalog=catalog) == (
        "Search 1,500 models…"
    )
