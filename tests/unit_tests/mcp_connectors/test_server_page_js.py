"""``mcp-server-page.js``, the per-tool switches to the stored tool filter, driven under node."""

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

MCP_SERVER_PAGE_JS = DAIV_DIR / "mcp_connectors" / "static" / "mcp_connectors" / "js" / "mcp-server-page.js"

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const sandbox = { window: {} };
vm.createContext(sandbox);
vm.runInContext(readFileSync(payload.source, "utf8"), sandbox);
process.stdout.write(JSON.stringify(sandbox.window[payload.fn](payload.kwargs)));
"""

NAMES = ["a", "b", "c"]


def _run(fn: str, **kwargs):
    return run_node(HARNESS, {"source": str(MCP_SERVER_PAGE_JS), "fn": fn, "kwargs": kwargs})


def test_all_on_and_keep_new_is_none():
    assert _run("toolFilterFromSwitches", names=NAMES, on=NAMES, keepNewOn=True) == {"mode": "none", "items": []}


def test_some_off_and_keep_new_is_block_of_the_off_ones():
    assert _run("toolFilterFromSwitches", names=NAMES, on=["a"], keepNewOn=True) == {
        "mode": "block",
        "items": ["b", "c"],
    }


def test_keep_new_off_is_allow_of_the_on_ones():
    assert _run("toolFilterFromSwitches", names=NAMES, on=["c", "a"], keepNewOn=False) == {
        "mode": "allow",
        "items": ["a", "c"],
    }


def test_all_off_without_keep_new_is_allow_of_nothing():
    assert _run("toolFilterFromSwitches", names=NAMES, on=[], keepNewOn=False) == {"mode": "allow", "items": []}


@pytest.mark.parametrize(
    ("mode", "items", "expected"),
    [
        ("none", [], {"on": ["a", "b", "c"], "keepNewOn": True}),
        ("block", ["b"], {"on": ["a", "c"], "keepNewOn": True}),
        ("allow", ["c"], {"on": ["c"], "keepNewOn": False}),
    ],
)
def test_switches_from_stored_filter(mode, items, expected):
    assert _run("switchesFromToolFilter", mode=mode, items=items, names=NAMES) == expected


def test_round_trip_keeps_a_no_longer_offered_name():
    sw = _run("switchesFromToolFilter", mode="block", items=["gone"], names=["a", "gone"])
    assert _run("toolFilterFromSwitches", names=["a", "gone"], on=sw["on"], keepNewOn=sw["keepNewOn"]) == {
        "mode": "block",
        "items": ["gone"],
    }


PAGE_HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const sandbox = { window: {} };
vm.createContext(sandbox);
vm.runInContext(readFileSync(payload.source, "utf8"), sandbox);
const page = sandbox.window.mcpServerPage(payload.init);
for (const [key, value] of Object.entries(payload.set || {})) page[key] = value;
process.stdout.write(JSON.stringify({
  filterMode: page.filterMode,
  filterItems: page.filterItems,
  on: page.on,
  keepNewOn: page.keepNewOn,
  shown: page.toolNames.filter((name) => page.shows(name)),
  matchCount: page.matchCount,
  allOff: page.allOff,
}));
"""


def _page(init, **set_):
    return run_node(PAGE_HARNESS, {"source": str(MCP_SERVER_PAGE_JS), "init": init, "set": set_})


def test_page_posts_an_untouched_stored_filter_back():
    page = _page({"toolNames": ["a", "gone"], "filterMode": "allow", "filterItems": ["gone"]})
    assert (page["filterMode"], page["filterItems"]) == ("allow", ["gone"])
    assert (page["on"], page["keepNewOn"]) == (["gone"], False)


def test_page_switching_a_tool_off_posts_a_block_filter():
    page = _page({"toolNames": ["a", "b"], "filterMode": "none", "filterItems": []}, on=["a"])
    assert (page["filterMode"], page["filterItems"]) == ("block", ["b"])


def test_page_shows_the_first_eight_matching_rows_until_show_all():
    names = [f"tool_{i}" for i in range(10)]
    page = _page({"toolNames": names})
    assert page["shown"] == names[:8]
    assert page["matchCount"] == 10
    assert _page({"toolNames": names}, showAll=True)["shown"] == names


def test_page_narrows_rows_by_query_and_view():
    init = {
        "toolNames": ["list_issues", "create_issue", "list_projects"],
        "filterMode": "block",
        "filterItems": ["create_issue"],
    }
    assert _page(init, toolQuery="LIST")["shown"] == ["list_issues", "list_projects"]
    assert _page(init, toolView="off")["shown"] == ["create_issue"]
    assert _page(init, toolView="on", toolQuery="proj")["shown"] == ["list_projects"]


def test_page_flags_every_tool_switched_off():
    init = {"toolNames": ["a", "b"]}
    assert _page(init, on=[])["allOff"] is True
    assert _page(init, on=[], keepNewOn=False)["allOff"] is True
    assert _page(init, on=["a"])["allOff"] is False
    assert _page({"toolNames": []})["allOff"] is False


def test_page_flags_every_offered_tool_off_as_the_server_does_with_a_gone_one_on():
    init = {"toolNames": ["a", "b", "gone"], "offeredNames": ["a", "b"]}
    assert _page(init, on=["gone"], keepNewOn=True)["allOff"] is True
    assert _page(init, on=["gone", "a"], keepNewOn=True)["allOff"] is False
    assert _page(init, on=["gone"], keepNewOn=False)["allOff"] is False


ACTION_HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const calls = [];
const sandbox = {
  window: {},
  URLSearchParams,
  FormData: class {},
  fetch: async (url) => {
    calls.push(url);
    return { json: async () => payload.response };
  },
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(payload.source, "utf8"), sandbox);
const page = sandbox.window.mcpServerPage(payload.init);
page.$refs = { form: {} };
for (const [key, value] of Object.entries(payload.set || {})) page[key] = value;
if (payload.action) await page[payload.action]();
process.stdout.write(JSON.stringify({
  calls,
  testState: page.testState,
  toolNames: page.toolNames,
  tools: page.tools,
  on: page.on,
  iconHtml: page.iconHtml,
  filterMode: page.filterMode,
  filterItems: page.filterItems,
  nameState: page.nameState,
  nameError: page.nameError,
}));
"""


def _act(action, init, response=None, **set_):
    payload = {"source": str(MCP_SERVER_PAGE_JS), "init": init, "action": action, "response": response, "set": set_}
    return run_node(ACTION_HARNESS, payload)


TESTED = {
    "ok": True,
    "tools": [
        {"name": "a", "description": "reads", "read_only": True},
        {"name": "b", "description": "", "read_only": None},
    ],
    "elapsed_ms": 12,
    "icon_html": "<span>L</span>",
}


def test_test_probes_with_the_scope_picked_now():
    page = _act("test", {"testUrl": "/t/", "scope": "user", "mode": "create"}, TESTED, scope="global")
    assert page["calls"] == ["/t/?scope=global"]


def test_create_test_lists_the_tools_with_the_kept_filter_and_icon():
    init = {"testUrl": "/t/", "mode": "create", "toolsFromTest": True, "filterMode": "block", "filterItems": ["b"]}
    page = _act("test", init, TESTED)
    assert page["testState"] == "ok"
    assert page["toolNames"] == ["a", "b"]
    assert [tool["name"] for tool in page["tools"]] == ["a", "b"]
    assert page["on"] == ["a"]
    assert (page["filterMode"], page["filterItems"]) == ("block", ["b"])
    assert page["iconHtml"] == "<span>L</span>"


def test_edit_test_leaves_the_server_rendered_tools_alone():
    page = _act("test", {"testUrl": "/t/", "mode": "edit", "toolNames": ["x"]}, TESTED)
    assert page["testState"] == "ok"
    assert page["toolNames"] == ["x"]
    assert page["iconHtml"] == ""


@pytest.mark.parametrize(
    ("mode", "items", "on", "posted"),
    [
        ("block", ["b"], ["a"], ("block", ["b"])),
        ("allow", ["a", "gone"], ["a"], ("allow", ["a"])),
        ("none", [], ["a", "b"], ("none", [])),
    ],
)
def test_edit_test_fills_an_unsynced_page_with_the_stored_filters_switches(mode, items, on, posted):
    init = {"testUrl": "/t/", "mode": "edit", "toolsFromTest": True, "filterMode": mode, "filterItems": items}
    page = _act("test", init, TESTED)
    assert page["toolNames"] == ["a", "b"]
    assert [tool["name"] for tool in page["tools"]] == ["a", "b"]
    assert page["on"] == on
    assert (page["filterMode"], page["filterItems"]) == posted


def test_untested_create_posts_the_filter_it_was_given():
    page = _act(None, {"mode": "create", "filterMode": "allow", "filterItems": ["kept"]})
    assert (page["filterMode"], page["filterItems"]) == ("allow", ["kept"])


def test_check_name_asks_with_the_name_and_scope():
    init = {"nameCheckUrl": "/n/", "mode": "create", "scope": "global", "name": " linear "}
    page = _act("checkName", init, {"ok": False, "error": "taken"})
    assert page["calls"] == ["/n/?name=linear&scope=global"]
    assert (page["nameState"], page["nameError"]) == ("error", "taken")
    assert _act("checkName", init, {"ok": True})["nameState"] == "ok"


def test_check_name_skips_an_empty_name():
    page = _act("checkName", {"nameCheckUrl": "/n/", "mode": "create", "name": "  "}, {"ok": True})
    assert page["calls"] == []
    assert page["nameState"] == "idle"
