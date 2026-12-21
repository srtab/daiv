"""``mcp-selection.js``, the MCP servers menu's state the chat and the schedule page share, driven under node."""

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

MCP_SELECTION_JS = DAIV_DIR / "mcp_connectors" / "static" / "mcp_connectors" / "js" / "mcp-selection.js"

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const sandbox = { window: {} };
vm.createContext(sandbox);
vm.runInContext(readFileSync(payload.source, "utf8"), sandbox);
const { mcpSelection, mergeAlpine } = sandbox.window;
// __BODY__
"""

CATALOG = [
    {"name": "sentry", "is_default": True, "available": True},
    {"name": "grafana", "is_default": False, "available": True},
    {"name": "jira", "is_default": False, "available": False},
]


def _run(body: str, **payload):
    return run_node(HARNESS.replace("// __BODY__", body), {"source": str(MCP_SELECTION_JS), **payload})


def test_no_stored_selection_means_the_defaults():
    body = """
const state = mcpSelection({ catalog: payload.catalog, selected: null });
process.stdout.write(JSON.stringify({ selected: state.mcpSelected, dirty: state.mcpDirty }));
"""
    assert _run(body, catalog=CATALOG) == {"selected": ["sentry"], "dirty": False}


def test_a_stored_selection_keeps_only_servers_in_the_catalog():
    body = """
const state = mcpSelection({ catalog: payload.catalog, selected: ["grafana", "gone"] });
process.stdout.write(JSON.stringify({ selected: state.mcpSelected, dirty: state.mcpDirty }));
"""
    assert _run(body, catalog=CATALOG) == {"selected": ["grafana"], "dirty": True}


def test_merged_getters_stay_live():
    body = """
const page = mergeAlpine({ own: 1 }, mcpSelection({ catalog: payload.catalog, selected: null }));
page.toggleMcp("grafana");
page.toggleMcp("jira");
process.stdout.write(JSON.stringify({ own: page.own, selected: page.mcpSelected, dirty: page.mcpDirty }));
"""
    assert _run(body, catalog=CATALOG) == {"own": 1, "selected": ["sentry", "grafana"], "dirty": True}


WITH_A_BROKEN_SERVER = [*CATALOG, {"name": "figma", "is_default": True, "available": False}]

MENU = """
const page = mergeAlpine({
  sheet: "",
  toggleSheet(name) { this.sheet = this.sheet === name ? "" : name; },
  closeSheet() { this.sheet = ""; },
  $nextTick: (fn) => fn(),
}, mcpSelection({ catalog: payload.catalog, selected: payload.selected ?? null }));
const counts = () => [page.mcpOnCount, page.mcpGroupOnCount(true), page.mcpGroupOnCount(false)];
"""


def test_switching_a_server_moves_the_counts_and_the_dot():
    body = """
const before = [...counts(), page.mcpDirty];
page.toggleMcp("grafana");
process.stdout.write(JSON.stringify([before, [...counts(), page.mcpDirty]]));
"""
    assert _run(MENU + body, catalog=CATALOG) == [[1, 1, 0, False], [2, 1, 1, True]]


def test_turning_all_off_empties_the_count_and_hides_its_button():
    body = """
const before = page.mcpCanClear;
page.selectNoMcp();
process.stdout.write(JSON.stringify([before, page.mcpCanClear, page.mcpDirty, ...counts()]));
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
page.selectNoMcp();
process.stdout.write(JSON.stringify([page.mcpSelected, page.mcpOnCount, page.mcpCanClear]));
"""
    assert _run(MENU + body, catalog=WITH_A_BROKEN_SERVER) == [["figma"], 0, False]


def test_back_to_defaults_turns_active_servers_on_and_on_demand_ones_off():
    body = """
page.resetMcp();
process.stdout.write(JSON.stringify([page.mcpSelected, page.mcpDirty]));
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
page.mcpQuery = payload.query;
process.stdout.write(JSON.stringify({
  shown: payload.catalog.map((s) => s.name).filter((name) => page.mcpMatches(name)),
  groups: [page.mcpGroupMatches(true), page.mcpGroupMatches(false)],
  counts: counts(),
  canClear: page.mcpCanClear,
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
const before = page.mcpTriggerLabel();
page.toggleMcp("grafana");
process.stdout.write(JSON.stringify([before, page.mcpTriggerLabel(), page.mcpGroupCountLabel(false, 2)]));
"""
    assert _run(MENU + body, catalog=CATALOG) == [
        "MCP servers, 1 on",
        "MCP servers, 2 on, changed from the defaults",
        "1 of 2 on",
    ]


DOM = """
const focused = [];
const style = {};
const box = (top) => ({ getBoundingClientRect: () => ({ top }) });
page.$refs = {
  mcpMenu: {
    focus: () => focused.push("menu"),
    scrollIntoView() {},
    style: { setProperty: (key, value) => { style[key] = value; } },
  },
  mcpTrigger: {
    focus: () => focused.push("trigger"),
    closest: (selector) => box(selector === "main" ? 50 : payload.composerTop ?? 600),
  },
  ...(payload.filter ? { mcpFilter: { focus: () => focused.push("filter") } } : {}),
};
sandbox.window.matchMedia = (query) => ({ matches: query === "(pointer: fine)" && payload.finePointer });
"""


@pytest.mark.parametrize(
    ("has_filter", "fine_pointer", "target"), [(True, True, "filter"), (True, False, "menu"), (False, True, "menu")]
)
def test_opening_focuses_the_filter_only_where_typing_needs_no_touch_keyboard(has_filter, fine_pointer, target):
    body = """
page.mcpQuery = "left over";
page.toggleMcpMenu();
process.stdout.write(JSON.stringify([page.sheet, page.mcpQuery, focused]));
"""
    assert _run(MENU + DOM + body, catalog=CATALOG, filter=has_filter, finePointer=fine_pointer) == [
        "mcp",
        "",
        [target],
    ]


def test_closing_the_menu_hands_focus_back_to_the_trigger():
    body = """
page.sheet = "mcp";
page.closeMcpMenu();
process.stdout.write(JSON.stringify([page.sheet, focused]));
"""
    assert _run(MENU + DOM + body, catalog=CATALOG) == ["", ["trigger"]]


def test_escape_leaves_another_sheet_alone():
    body = """
page.sheet = "context";
page.closeMcpMenu();
process.stdout.write(JSON.stringify([page.sheet, focused]));
"""
    assert _run(MENU + DOM + body, catalog=CATALOG) == ["context", []]


@pytest.mark.parametrize(("composer_top", "room"), [(600, "534px"), (120, "240px")])
def test_the_menu_takes_the_room_above_the_composer(composer_top, room):
    body = """
page.toggleMcpMenu();
process.stdout.write(JSON.stringify(style));
"""
    assert _run(MENU + DOM + body, catalog=CATALOG, composerTop=composer_top) == {"--mcp-menu-room": room}


def test_the_counts_are_written_in_the_pages_number_format():
    catalog = [{"name": f"s{i}", "is_default": False, "available": True} for i in range(1500)]
    body = """
payload.catalog.forEach(({ name }) => page.toggleMcp(name));
process.stdout.write(JSON.stringify([page.mcpTriggerLabel(), page.mcpGroupCountLabel(false, 2000)]));
"""
    assert _run(MENU + body, catalog=catalog) == [
        "MCP servers, 1,500 on, changed from the defaults",
        "1,500 of 2,000 on",
    ]
