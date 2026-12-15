"""``schedule-page.js``, the schedule page's Alpine component, driven under node."""

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

SOURCES = [
    DAIV_DIR / "mcp_connectors" / "static" / "mcp_connectors" / "js" / "mcp-selection.js",
    DAIV_DIR / "schedules" / "static" / "schedules" / "js" / "schedule-page.js",
]

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const components = {};
const listeners = {};
const closed = [];
const sandbox = {
  window: {},
  document: { addEventListener: (name, fn) => { listeners[name] = fn; } },
  Alpine: { data: (name, factory) => { components[name] = factory; } },
  surfaceGroup: { join: (close) => () => closed.push(close) },
  setTimeout,
};
sandbox.window.surfaceGroup = sandbox.surfaceGroup;
vm.createContext(sandbox);
for (const source of payload.sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);
listeners["alpine:init"]();
const watchers = {};
const handlers = {};
let formState = "saved";
const page = components.schedulePage(payload.config);
page.$watch = (key, fn) => { watchers[key] = fn; };
page.$el = { addEventListener: (type, fn) => { (handlers[type] ??= []).push(fn); } };
page.$refs = { form: {} };
page._serialize = () => formState;
const fire = async (type) => {
  for (const fn of handlers[type] ?? []) fn();
  await new Promise((resolve) => setTimeout(resolve, 0));
};
page.init();
const set = (key, value) => { page[key] = value; watchers[key]?.(value); };
// __BODY__
"""

CATALOG = [{"name": "sentry", "is_default": True, "available": True}]


def _run(body: str, **config):
    return run_node(HARNESS.replace("// __BODY__", body), {"sources": [str(s) for s in SOURCES], "config": config})


def test_the_dirty_flag_reaches_the_template_gallery():
    body = """
const before = sandbox.window.__scheduleFormDirty;
set("dirty", true);
process.stdout.write(JSON.stringify([before, sandbox.window.__scheduleFormDirty]));
"""
    assert _run(body, dirty=False) == [False, True]


def test_a_re_rendered_form_starts_dirty():
    body = "process.stdout.write(JSON.stringify(sandbox.window.__scheduleFormDirty));"
    assert _run(body, dirty=True) is True


def test_the_options_sheet_toggles_and_joins_the_surface_group():
    body = """
page.toggleSheet("options");
const opened = page.sheet;
page.toggleSheet("options");
process.stdout.write(JSON.stringify({ opened, after: page.sheet, announced: closed.length }));
"""
    assert _run(body) == {"opened": "options", "after": "", "announced": 1}


def test_the_tools_selection_is_merged_in():
    body = """
page.selectNoMcp();
process.stdout.write(JSON.stringify({ selected: page.mcpSelected, dirty: page.mcpDirty }));
"""
    assert _run(body, catalog=CATALOG, selected=["sentry"]) == {"selected": [], "dirty": True}


def test_an_edit_marks_the_page_dirty_and_undoing_it_clears_it():
    body = """
await fire("pointerdown");
formState = "edited";
await fire("click");
const edited = page.dirty;
formState = "saved";
await fire("change");
process.stdout.write(JSON.stringify([edited, page.dirty, sandbox.window.__scheduleFormDirty]));
"""
    assert _run(body) == [True, False, False]


def test_changes_before_the_first_touch_are_the_baseline():
    body = """
formState = "seeded by a picker";
await fire("click");
await fire("keydown");
await fire("input");
process.stdout.write(JSON.stringify(page.dirty));
"""
    assert _run(body) is False


def test_a_re_rendered_form_stays_dirty_when_its_edits_are_undone():
    body = """
await fire("focusin");
await fire("change");
process.stdout.write(JSON.stringify(page.dirty));
"""
    assert _run(body, dirty=True) is True
