"""``tools-menu.js``, the Tools menu's state the chat and the schedule page share, driven under node."""

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

TOOLS_MENU_JS = DAIV_DIR / "mcp_connectors" / "static" / "mcp_connectors" / "js" / "tools-menu.js"

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const sandbox = { window: {} };
vm.createContext(sandbox);
vm.runInContext(readFileSync(payload.source, "utf8"), sandbox);
const { toolsMenu, mergeAlpine } = sandbox.window;
// __BODY__
"""

CATALOG = [
    {"name": "sentry", "is_default": True, "available": True},
    {"name": "grafana", "is_default": False, "available": True},
    {"name": "jira", "is_default": False, "available": False},
]


def _run(body: str, **payload):
    return run_node(HARNESS.replace("// __BODY__", body), {"source": str(TOOLS_MENU_JS), **payload})


def test_no_stored_selection_means_the_defaults():
    body = """
const state = toolsMenu({ servers: { catalog: payload.catalog } });
process.stdout.write(JSON.stringify({ selected: state.mcpSelected, dirty: state.toolsDirty }));
"""
    assert _run(body, catalog=CATALOG) == {"selected": ["sentry"], "dirty": False}


def test_a_stored_selection_keeps_only_servers_in_the_catalog():
    body = """
const state = toolsMenu({ servers: { catalog: payload.catalog, selected: ["grafana", "gone"] } });
process.stdout.write(JSON.stringify({ selected: state.mcpSelected, dirty: state.toolsDirty }));
"""
    assert _run(body, catalog=CATALOG) == {"selected": ["grafana"], "dirty": True}


def test_merged_getters_stay_live():
    body = """
const page = mergeAlpine({ own: 1 }, toolsMenu({ servers: { catalog: payload.catalog } }));
page.toggleMcp("grafana");
page.toggleMcp("jira");
process.stdout.write(JSON.stringify({ own: page.own, selected: page.mcpSelected, dirty: page.toolsDirty }));
"""
    assert _run(body, catalog=CATALOG) == {"own": 1, "selected": ["sentry", "grafana"], "dirty": True}


WITH_A_BROKEN_SERVER = [*CATALOG, {"name": "figma", "is_default": True, "available": False}]

MENU = """
const page = mergeAlpine({
  sheet: "",
  toggleSheet(name) { this.sheet = this.sheet === name ? "" : name; },
  closeSheet() { this.sheet = ""; },
  $nextTick: (fn) => fn(),
}, toolsMenu({
  servers: { catalog: payload.catalog, selected: payload.selected },
  plugins: { catalog: payload.plugins, selected: payload.pluginsOn },
}));
const counts = () => [page.toolsOnCount, page.toolsGroupOnCount(true), page.toolsGroupOnCount(false)];
"""


def test_switching_a_server_moves_the_counts_and_the_dot():
    body = """
const before = [...counts(), page.toolsDirty];
page.toggleMcp("grafana");
process.stdout.write(JSON.stringify([before, [...counts(), page.toolsDirty]]));
"""
    assert _run(MENU + body, catalog=CATALOG) == [[1, 1, 0, False], [2, 1, 1, True]]


def test_turning_all_off_empties_the_count_and_hides_its_button():
    body = """
const before = page.toolsCanClear;
page.switchAllToolsOff();
process.stdout.write(JSON.stringify([before, page.toolsCanClear, page.toolsDirty, ...counts()]));
"""
    assert _run(MENU + body, catalog=CATALOG) == [True, False, True, 0, 0, 0]


def test_a_server_that_cannot_load_stays_selected_and_never_counts():
    body = """
page.toggleMcp("grafana");
process.stdout.write(JSON.stringify([page.mcpSelected, ...counts()]));
"""
    assert _run(MENU + body, catalog=WITH_A_BROKEN_SERVER) == [["sentry", "figma", "grafana"], 2, 1, 1]


def test_turning_all_off_keeps_a_selected_server_that_cannot_load():
    body = """
page.switchAllToolsOff();
process.stdout.write(JSON.stringify([page.mcpSelected, page.toolsOnCount, page.toolsCanClear]));
"""
    assert _run(MENU + body, catalog=WITH_A_BROKEN_SERVER) == [["figma"], 0, False]


def test_back_to_defaults_turns_active_servers_on_and_on_demand_ones_off():
    body = """
page.resetTools();
process.stdout.write(JSON.stringify([page.mcpSelected, page.toolsDirty]));
"""
    assert _run(MENU + body, catalog=CATALOG, selected=["grafana"]) == [["sentry"], False]


@pytest.mark.parametrize(
    ("query", "shown", "groups"),
    [
        ("", ["sentry", "grafana", "jira"], [True, True]),
        (" GRAF ", ["grafana"], [False, True]),
        ("x", [], [False, False]),
    ],
)
def test_the_filter_narrows_the_rows_and_leaves_the_counts_whole(query, shown, groups):
    body = """
page.toolsQuery = payload.query;
process.stdout.write(JSON.stringify({
  shown: payload.catalog.map((s) => s.name).filter((name) => page.toolMatches(name)),
  groups: [page.toolsGroupMatches(true), page.toolsGroupMatches(false)],
  counts: counts(),
  canClear: page.toolsCanClear,
}));
"""
    assert _run(MENU + body, catalog=CATALOG, query=query) == {
        "shown": shown,
        "groups": groups,
        "counts": [1, 1, 0],
        "canClear": query == "",
    }


def test_the_trigger_label_says_how_many_are_on_and_when_that_changed():
    body = """
const before = page.toolsTriggerLabel();
page.toggleMcp("grafana");
process.stdout.write(JSON.stringify([before, page.toolsTriggerLabel(), page.toolsGroupCountLabel(false, 2)]));
"""
    assert _run(MENU + body, catalog=CATALOG) == ["Tools, 1 on", "Tools, 2 on, changed from the defaults", "1 of 2 on"]


DOM = """
const focused = [];
const style = {};
const box = (top) => ({ getBoundingClientRect: () => ({ top }) });
page.$refs = {
  toolsMenu: {
    focus: () => focused.push("menu"),
    scrollIntoView() {},
    style: { setProperty: (key, value) => { style[key] = value; } },
  },
  toolsTrigger: {
    focus: () => focused.push("trigger"),
    closest: (selector) => box(selector === "main" ? 50 : payload.composerTop ?? 600),
  },
  ...(payload.filter ? { toolsFilter: { focus: () => focused.push("filter") } } : {}),
};
sandbox.window.matchMedia = (query) => ({ matches: query === "(pointer: fine)" && payload.finePointer });
"""


@pytest.mark.parametrize(
    ("has_filter", "fine_pointer", "target"), [(True, True, "filter"), (True, False, "menu"), (False, True, "menu")]
)
def test_opening_focuses_the_filter_only_where_typing_needs_no_touch_keyboard(has_filter, fine_pointer, target):
    body = """
page.toolsQuery = "left over";
page.toggleToolsMenu();
process.stdout.write(JSON.stringify([page.sheet, page.toolsQuery, focused]));
"""
    assert _run(MENU + DOM + body, catalog=CATALOG, filter=has_filter, finePointer=fine_pointer) == [
        "tools",
        "",
        [target],
    ]


def test_closing_the_menu_hands_focus_back_to_the_trigger():
    body = """
page.sheet = "tools";
page.closeToolsMenu();
process.stdout.write(JSON.stringify([page.sheet, focused]));
"""
    assert _run(MENU + DOM + body, catalog=CATALOG) == ["", ["trigger"]]


def test_escape_leaves_another_sheet_alone():
    body = """
page.sheet = "context";
page.closeToolsMenu();
process.stdout.write(JSON.stringify([page.sheet, focused]));
"""
    assert _run(MENU + DOM + body, catalog=CATALOG) == ["context", []]


@pytest.mark.parametrize(("composer_top", "room"), [(600, "534px"), (120, "240px")])
def test_the_menu_takes_the_room_above_the_composer(composer_top, room):
    body = """
page.toggleToolsMenu();
process.stdout.write(JSON.stringify(style));
"""
    assert _run(MENU + DOM + body, catalog=CATALOG, composerTop=composer_top) == {"--tools-menu-room": room}


def test_the_counts_are_written_in_the_pages_number_format():
    catalog = [{"name": f"s{i}", "is_default": False, "available": True} for i in range(1500)]
    body = """
payload.catalog.forEach(({ name }) => page.toggleMcp(name));
process.stdout.write(JSON.stringify([page.toolsTriggerLabel(), page.toolsGroupCountLabel(false, 2000)]));
"""
    assert _run(MENU + body, catalog=catalog) == ["Tools, 1,500 on, changed from the defaults", "1,500 of 2,000 on"]


PLUGINS = [
    {"name": "devkit", "is_default": True, "available": True},
    {"name": "sentry", "is_default": False, "available": True},
    {"name": "hooks", "is_default": True, "available": False},
]


def test_a_plugin_and_a_server_of_one_name_switch_apart():
    body = """
page.togglePlugin("sentry");
const both = [page.isMcpOn("sentry"), page.isPluginOn("sentry")];
page.toggleMcp("sentry");
process.stdout.write(JSON.stringify([both, [page.isMcpOn("sentry"), page.isPluginOn("sentry")]]));
"""
    assert _run(MENU + body, catalog=CATALOG, plugins=PLUGINS) == [[True, True], [False, True]]


def test_the_counts_and_the_dot_cover_both_kinds():
    body = """
const before = [...counts(), page.toolsDirty];
page.togglePlugin("devkit");
process.stdout.write(JSON.stringify([before, [...counts(), page.toolsDirty]]));
"""
    assert _run(MENU + body, catalog=CATALOG, plugins=PLUGINS) == [[2, 2, 0, False], [1, 1, 0, True]]


def test_turn_all_off_and_back_to_defaults_reach_both_kinds():
    body = """
page.switchAllToolsOff();
const off = [page.mcpSelected, page.pluginsSelected, page.toolsOnCount];
page.resetTools();
process.stdout.write(JSON.stringify([off, [page.mcpSelected, page.pluginsSelected, page.toolsDirty]]));
"""
    assert _run(MENU + body, catalog=CATALOG, plugins=PLUGINS, pluginsOn=["sentry", "hooks"]) == [
        [[], ["hooks"], 0],
        [["sentry"], ["devkit", "hooks"], False],
    ]


@pytest.mark.parametrize(
    ("query", "groups"), [("devkit", [True, False]), ("sentry", [True, True]), ("hooks", [False, False])]
)
def test_the_filter_reaches_the_plugins_the_menu_lists(query, groups):
    body = """
page.toolsQuery = payload.query;
process.stdout.write(JSON.stringify([page.toolsGroupMatches(true), page.toolsGroupMatches(false)]));
"""
    assert _run(MENU + body, catalog=CATALOG, plugins=PLUGINS, query=query) == groups


@pytest.mark.parametrize(
    ("touch", "sent"),
    [
        ("", {}),
        ('page.togglePlugin("sentry");', {"plugins": {"devkit": True, "sentry": True, "hooks": True}}),
        ('page.toggleMcp("grafana");', {"mcp_servers": {"sentry": True, "grafana": True, "jira": False}}),
        (
            "page.switchAllToolsOff();",
            {
                "mcp_servers": {"sentry": False, "grafana": False, "jira": False},
                "plugins": {"devkit": False, "sentry": False, "hooks": True},
            },
        ),
        (
            "page.resetTools();",
            {
                "mcp_servers": {"sentry": True, "grafana": False, "jira": False},
                "plugins": {"devkit": True, "sentry": False, "hooks": True},
            },
        ),
    ],
)
def test_only_the_touched_kind_is_sent(touch, sent):
    body = touch + "process.stdout.write(JSON.stringify(page.toolsRequest()));"

    assert _run(MENU + body, catalog=CATALOG, plugins=PLUGINS) == sent


NESTED = [
    {"name": "sentry", "label": "sentry", "plugin": "", "is_default": True, "available": True},
    {"name": "plugin:devkit:docs", "label": "docs", "plugin": "devkit", "is_default": True, "available": True},
    {"name": "plugin:devkit:ci", "label": "ci", "plugin": "devkit", "is_default": False, "available": True},
]


def test_a_plugins_servers_never_count_and_still_move_the_dot():
    body = """
const before = [...counts(), page.toolsDirty];
page.toggleMcp("plugin:devkit:docs");
process.stdout.write(JSON.stringify([before, [...counts(), page.toolsDirty]]));
"""
    assert _run(MENU + body, catalog=NESTED, plugins=PLUGINS) == [[2, 2, 0, False], [2, 2, 0, True]]


def test_turning_all_off_leaves_a_plugins_servers_and_back_to_defaults_resets_them():
    body = """
page.toggleMcp("plugin:devkit:ci");
page.switchAllToolsOff();
const off = page.mcpSelected;
page.resetTools();
process.stdout.write(JSON.stringify([off, page.mcpSelected]));
"""
    assert _run(MENU + body, catalog=NESTED, plugins=PLUGINS) == [
        ["plugin:devkit:docs", "plugin:devkit:ci"],
        ["sentry", "plugin:devkit:docs"],
    ]


FOLD = """
const seen = [];
const look = () => seen.push([
  page.showsPluginServers("devkit"), page.canTogglePluginServers("devkit"), page.pluginServersLabel("devkit"),
]);
"""


def test_a_plugin_switched_off_folds_its_servers_and_brings_them_back_as_they_were():
    body = """
look();
page.togglePluginServers("devkit");
page.toggleMcp("plugin:devkit:docs");
look();
page.togglePlugin("devkit");
look();
page.togglePlugin("devkit");
look();
process.stdout.write(JSON.stringify([seen, page.isMcpOn("plugin:devkit:docs")]));
"""
    show, hide = "Show devkit’s MCP servers", "Hide devkit’s MCP servers"
    assert _run(MENU + FOLD + body, catalog=NESTED, plugins=PLUGINS) == [
        [[False, True, show], [True, True, hide], [True, False, show], [True, True, hide]],
        False,
    ]


@pytest.mark.parametrize(
    ("query", "groups", "plugin_shown", "unfolded", "servers"),
    [
        ("doc", [True, False], True, True, ["docs"]),
        ("devkit", [True, False], True, False, ["docs", "ci"]),
        ("d", [True, False], True, True, ["docs", "ci"]),
        ("sentry", [True, True], False, False, []),
    ],
)
def test_the_filter_finds_a_plugin_by_its_servers(query, groups, plugin_shown, unfolded, servers):
    body = """
page.toolsQuery = payload.query;
process.stdout.write(JSON.stringify([
  [page.toolsGroupMatches(true), page.toolsGroupMatches(false)],
  page.pluginMatches("devkit"),
  page.showsPluginServers("devkit"),
  ["docs", "ci"].filter((label) => page.pluginServerMatches("devkit", label)),
]));
"""
    found = _run(MENU + body, catalog=NESTED, plugins=PLUGINS, query=query)
    assert found == [groups, plugin_shown, unfolded, servers]
