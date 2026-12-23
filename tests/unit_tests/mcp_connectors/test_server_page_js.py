"""``mcp-server-page.js``, the per-tool switches to the stored tool filter, driven under node."""

import json
import re

from django.urls import reverse
from django.utils import timezone

import pytest
from mcp_connectors.models import MCPServer

from tests.unit_tests.htmltree import ElementStack
from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

SOURCES = [
    str(DAIV_DIR / "core" / "static" / "core" / "js" / "unsaved-edits.js"),
    str(DAIV_DIR / "mcp_connectors" / "static" / "mcp_connectors" / "js" / "mcp-server-page.js"),
]

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const sandbox = { window: {} };
vm.createContext(sandbox);
for (const source of payload.sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);
process.stdout.write(JSON.stringify(sandbox.window[payload.fn](payload.kwargs)));
"""

NAMES = ["a", "b", "c"]


def _run(fn: str, **kwargs):
    return run_node(HARNESS, {"sources": SOURCES, "fn": fn, "kwargs": kwargs})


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
for (const source of payload.sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);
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
    return run_node(PAGE_HARNESS, {"sources": SOURCES, "init": init, "set": set_})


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
    assert _page(init, on=["gone"], keepNewOn=False)["allOff"] is True
    assert _page(init, on=["gone", "b"], keepNewOn=False)["allOff"] is False


ACTION_HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const calls = [];
let page;
let response;
const sandbox = {
  window: {},
  URLSearchParams,
  // The form as the hidden filter inputs post it once Alpine has bound them.
  FormData: class {
    constructor() {
      return [["tool_filter_mode", page.filterMode], ["tool_filter_items", page.filterItems.join("\\n")]];
    }
  },
  fetch: async (url) => {
    calls.push(url);
    return { json: async () => response };
  },
};
vm.createContext(sandbox);
for (const source of payload.sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);
page = sandbox.window.mcpServerPage(payload.init);
page.$refs = { form: { elements: [] } };
page.$nextTick = (callback) => queueMicrotask(callback);
if (payload.track) page._baseline = page._serialize();
for (const step of payload.steps) {
  for (const [key, value] of Object.entries(step.set || {})) page[key] = value;
  response = step.response;
  if (step.action) await page[step.action]();
}
await new Promise((resolve) => setTimeout(resolve));
process.stdout.write(JSON.stringify({
  calls,
  testState: page.testState,
  toolNames: page.toolNames,
  offeredNames: page.offeredNames,
  tools: page.tools,
  on: page.on,
  keepNewOn: page.keepNewOn,
  fallbackMode: page.fallbackMode,
  iconHtml: page.iconHtml,
  filterMode: page.filterMode,
  filterItems: page.filterItems,
  allOff: page.allOff,
  dirty: page.dirty,
  nameState: page.nameState,
  nameError: page.nameError,
}));
"""


def _act(action, init, response=None, **set_):
    return _steps(init, {"action": action, "response": response, "set": set_})


def _steps(init, *steps, track=False):
    payload = {"sources": SOURCES, "init": init, "steps": steps, "track": track}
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


def test_test_of_a_service_accounts_server_names_its_owner():
    page = _act("test", {"testUrl": "/t/", "scope": "user", "owner": 7, "mode": "edit"}, TESTED)
    assert page["calls"] == ["/t/?scope=user&owner=7"]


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


def _unsynced(mode="none", items=()):
    return {"testUrl": "/t/", "mode": "edit", "toolsFromTest": True, "filterMode": mode, "filterItems": list(items)}


NO_TOOLS = {"ok": True, "tools": [], "elapsed_ms": 3, "icon_html": ""}


@pytest.mark.parametrize(
    ("mode", "items", "names", "on", "posted"),
    [
        ("block", ["b"], ["a", "b"], ["a"], ("block", ["b"])),
        ("block", ["b", "x"], ["a", "b", "x"], ["a"], ("block", ["b", "x"])),
        ("allow", ["a", "gone"], ["a", "b", "gone"], ["a", "gone"], ("allow", ["a", "gone"])),
        ("none", [], ["a", "b"], ["a", "b"], ("none", [])),
    ],
)
def test_edit_test_fills_an_unsynced_page_with_the_stored_filters_switches(mode, items, names, on, posted):
    page = _act("test", _unsynced(mode, items), TESTED)
    assert page["toolNames"] == names
    assert page["offeredNames"] == ["a", "b"]
    assert [tool["name"] for tool in page["tools"]] == names
    assert page["on"] == on
    assert (page["filterMode"], page["filterItems"]) == posted


def test_edit_test_lists_a_blocked_tool_the_server_no_longer_offers():
    page = _act("test", _unsynced("block", ["x"]), TESTED)
    assert page["toolNames"] == ["a", "b", "x"]
    assert page["offeredNames"] == ["a", "b"]
    assert [tool.get("available", True) for tool in page["tools"]] == [True, True, False]
    assert (page["on"], page["keepNewOn"]) == (["a", "b"], True)
    assert (page["filterMode"], page["filterItems"]) == ("block", ["x"])
    assert page["allOff"] is False


def test_edit_test_starts_from_the_fallbacks_edits():
    edits = {"fallbackMode": "block", "fallbackItems": "b\n x \n\nb"}
    page = _act("test", _unsynced("allow", ["a"]), TESTED, **edits)
    assert page["toolNames"] == ["a", "b", "x"]
    assert page["on"] == ["a"]
    assert (page["filterMode"], page["filterItems"]) == ("block", ["b", "x"])


def test_second_test_without_tools_keeps_the_switched_off_tools_as_gone_rows():
    page = _steps(
        _unsynced(),
        {"action": "test", "response": TESTED},
        {"action": "test", "response": NO_TOOLS, "set": {"on": ["a"]}},
    )
    assert page["toolNames"] == ["b"]
    assert page["offeredNames"] == []
    assert page["tools"] == [{"name": "b", "description": "", "read_only": None, "available": False}]
    assert (page["filterMode"], page["filterItems"]) == ("block", ["b"])
    assert page["allOff"] is False


def test_second_test_without_tools_leaves_the_fallback_holding_the_switches_filter():
    page = _steps(
        _unsynced("allow", ["a"]),
        {"action": "test", "response": TESTED},
        {"action": "test", "response": NO_TOOLS, "set": {"on": ["a", "b"], "keepNewOn": True}},
    )
    assert page["toolNames"] == []
    assert page["fallbackMode"] == "none"
    assert (page["filterMode"], page["filterItems"]) == ("none", [])


def test_a_test_of_a_none_filter_with_leftover_items_lists_no_gone_rows_and_stays_clean():
    page = _steps(_unsynced("none", ["stale"]), {"action": "test", "response": TESTED}, track=True)
    assert page["toolNames"] == ["a", "b"]
    assert [tool.get("available", True) for tool in page["tools"]] == [True, True]
    assert (page["filterMode"], page["filterItems"]) == ("none", [])
    assert page["dirty"] is False


def test_a_test_after_a_fallback_edit_keeps_the_page_dirty():
    step = {"action": "test", "response": TESTED, "set": {"fallbackItems": "b"}}
    page = _steps(_unsynced("allow", ["a"]), step, track=True)
    assert (page["filterMode"], page["filterItems"]) == ("allow", ["b"])
    assert page["dirty"] is True


def test_a_test_that_keeps_the_posted_filter_leaves_the_page_clean():
    page = _steps(_unsynced("block", ["x"]), {"action": "test", "response": TESTED}, track=True)
    assert page["dirty"] is False


@pytest.mark.parametrize("items", [["x", "b"], ["b", "b"], ["b", "x", "b"]], ids=["reordered", "duplicated", "both"])
def test_a_test_that_only_reorders_or_dedupes_the_filter_leaves_the_page_clean(items):
    page = _steps(_unsynced("block", items), {"action": "test", "response": TESTED}, track=True)
    assert page["filterMode"] == "block"
    assert page["dirty"] is False


@pytest.mark.parametrize(("lines", "dirty"), [("b\n\n x", False), ("b", True)])
def test_reordering_the_fallback_lines_is_not_an_edit(lines, dirty):
    step = {"action": "_checkDirty", "set": {"fallbackItems": lines}}
    assert _steps(_unsynced("block", ["x", "b"]), step, track=True)["dirty"] is dirty


def test_untested_create_posts_the_filter_it_was_given():
    page = _act(None, {"mode": "create", "filterMode": "allow", "filterItems": ["kept"]})
    assert (page["filterMode"], page["filterItems"]) == ("allow", ["kept"])


def test_check_name_asks_with_the_name_and_scope():
    init = {"nameCheckUrl": "/n/", "mode": "create", "scope": "global", "name": " linear "}
    page = _act("checkName", init, {"ok": False, "error": "taken"})
    assert page["calls"] == ["/n/?name=linear&scope=global"]
    assert (page["nameState"], page["nameError"]) == ("error", "taken")
    assert _act("checkName", init, {"ok": True})["nameState"] == "ok"


def test_check_name_of_a_service_accounts_server_names_its_owner():
    init = {"nameCheckUrl": "/n/", "mode": "create", "scope": "user", "owner": 7, "name": "x"}
    page = _act("checkName", init, {"ok": True})
    assert page["calls"] == ["/n/?name=x&scope=user&owner=7"]


def test_check_name_skips_an_empty_name():
    page = _act("checkName", {"nameCheckUrl": "/n/", "mode": "create", "name": "  "}, {"ok": True})
    assert page["calls"] == []
    assert page["nameState"] == "idle"


STATUS_HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const submits = [];
const focused = [];
const loads = [];
let page;
const location = { href: "/mcp/1/", replace: (url) => loads.push(url), reload: () => loads.push("reload") };
const window = Object.assign(new EventTarget(), { location });
const sandbox = {
  window,
  setTimeout,
  // The manage page's status form: the token, where to go back to and the picked status.
  FormData: class {
    constructor() {
      return [["csrfmiddlewaretoken", "t"], ["next", "/mcp/1/"], ["status", page.status]];
    }
  },
};
vm.createContext(sandbox);
for (const source of payload.sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);
page = sandbox.window.mcpServerPage(payload.init);
page.$el = new EventTarget();
page.$refs = {
  form: {
    elements: [],
    requestSubmit: () => submits.push("requestSubmit"),
    submit: () => submits.push("submit"),
    querySelector: (selector) => ({ focus: () => focused.push(selector) }),
  },
};
page.$nextTick = (callback) => queueMicrotask(callback);
// The form's own `@submit` guard, which sees the event before it bubbles to the page root.
let stopSubmit = false;
page.$el.addEventListener("submit", (event) => stopSubmit && event.preventDefault());
page.init();
const seen = [];
for (const step of payload.steps) {
  if (step.status) page.status = step.status;
  if (step.event) page.$el.dispatchEvent(new Event(step.event));
  if (step.submit) {
    stopSubmit = step.submit === "stopped";
    page.$el.dispatchEvent(new Event("submit", { cancelable: true }));
  }
  if (step.action) page[step.action]();
  if ("restored" in step) window.dispatchEvent(Object.assign(new Event("pageshow"), { persisted: step.restored }));
  await new Promise((resolve) => setTimeout(resolve));
  seen.push({ status: page.status, dirty: page.dirty });
}
process.stdout.write(JSON.stringify({ seen, submits, focused, loads }));
"""


def _status_steps(*steps, status="active", dirty=False):
    init = {"mode": "edit", "status": status, "dirty": dirty}
    payload = {"sources": SOURCES, "init": init, "steps": steps}
    return run_node(STATUS_HARNESS, payload)


def test_picking_a_status_marks_the_page_dirty_without_submitting_and_discard_restores_it():
    result = _status_steps(
        {"event": "focusin"},
        {"status": "on-demand", "event": "change"},
        {"status": "disabled", "event": "change"},
        {"action": "discard"},
    )
    assert result["seen"] == [
        {"status": "active", "dirty": False},
        {"status": "on-demand", "dirty": True},
        {"status": "disabled", "dirty": True},
        {"status": "active", "dirty": False},
    ]
    assert result["submits"] == []
    assert result["focused"] == ['input[name="status"]:checked']


def test_picking_the_stored_status_again_leaves_the_page_clean():
    result = _status_steps(
        {"event": "focusin"},
        {"status": "active", "event": "change"},
        {"status": "on-demand", "event": "change"},
        status="on-demand",
    )
    assert [step["dirty"] for step in result["seen"]] == [False, True, False]


EDITED = ({"event": "focusin"}, {"status": "on-demand", "event": "change"})


def test_a_page_restored_from_the_back_forward_cache_after_it_submitted_reloads():
    result = _status_steps(*EDITED, {"submit": "sent"}, {"restored": True})
    assert result["seen"][-1]["dirty"] is True
    assert result["loads"] == ["/mcp/1/"]


@pytest.mark.parametrize(
    ("steps", "loads_dirty", "dirty"),
    [
        ([{"restored": True}], False, False),
        ([*EDITED, {"restored": False}], False, True),
        ([*EDITED, {"restored": True}], False, True),
        ([*EDITED, {"submit": "stopped"}, {"restored": True}], False, True),
        ([{"restored": True}], True, True),
    ],
    ids=["clean-restored", "dirty-fresh-load", "dirty-left-by-a-link", "submit-stopped", "rejected-save-restored"],
)
def test_a_page_that_has_not_submitted_is_not_reloaded(steps, loads_dirty, dirty):
    result = _status_steps(*steps, dirty=loads_dirty)
    assert result["seen"][-1]["dirty"] is dirty
    assert result["loads"] == []


EXPR_HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const sandbox = { window: {} };
vm.createContext(sandbox);
for (const source of payload.sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);
const page = sandbox.window.mcpServerPage(payload.init);
const read = new Function("s", `with (s) { return (${payload.expr}); }`);
process.stdout.write(JSON.stringify(payload.states.map((state) => read(Object.assign(page, state)))));
"""


class _PageBindings(ElementStack):
    """The Tools card count's ``x-text`` and every ``role="status"`` element with its ancestors' classes."""

    def __init__(self):
        super().__init__()
        self.count_expr: str | None = None
        self.live: list[tuple[dict[str, str | None], list[str]]] = []

    def visit(self, tag, classes, attrs):
        if "mcp-tools__count" in classes:
            self.count_expr = attrs["x-text"]
        if attrs.get("role") == "status":
            self.live.append((attrs, [c for _tag, ancestor in self.stack for c in ancestor]))


def _page_bindings(client, server):
    body = client.get(reverse("mcp_connectors:detail", args=[server.pk])).content.decode()
    init = json.loads(
        re.search(r'<script id="mcp-server-page-init" type="application/json">(.*?)</script>', body).group(1)
    )
    parser = _PageBindings()
    parser.feed(body)
    return parser, init, body


def _read(expr, init, *states):
    return run_node(EXPR_HARNESS, {"sources": SOURCES, "init": init, "expr": expr, "states": states})


@pytest.mark.django_db
def test_the_tools_card_counts_only_offered_tools_as_the_head_does(admin_client):
    server = MCPServer.objects.create(
        name="g1",
        transport="http",
        url="https://g.test/mcp",
        tool_filter_mode="allow",
        tool_filter_items=["a", "gone"],
        discovered_tools=[{"name": "a"}, {"name": "b"}],
        tools_synced_at=timezone.now(),
    )
    bindings, init, body = _page_bindings(admin_client, server)
    assert "1 of 2 tools on" in body
    states = ({}, {"on": ["a", "b", "gone"]}, {"on": ["gone"]})
    assert _read(bindings.count_expr, init, *states) == ["1 of 2 on", "2 of 2 on", "0 of 2 on"]


@pytest.mark.django_db
@pytest.mark.parametrize("owner", [True, False], ids=["edit", "manage"])
def test_one_hidden_status_line_announces_unsaved_changes(admin_client, admin_user, member_user, owner):
    server = MCPServer.objects.create(
        name="mine", scope="user", user=admin_user if owner else member_user, transport="http", url="https://u.test/mcp"
    )
    bindings, init, _body = _page_bindings(admin_client, server)
    assert len(bindings.live) == 1
    attrs, ancestors = bindings.live[0]
    assert "sr-only" in attrs["class"].split()
    assert "save-bar" not in ancestors
    assert "x-show" not in attrs
    assert _read(attrs["x-text"], init, {"dirty": False}, {"dirty": True}, {"dirty": False}) == [
        "",
        "Unsaved changes",
        "",
    ]


def test_the_tool_counts_are_written_in_the_pages_number_format():
    names = [f"t{i}" for i in range(4000)]
    init = {"toolNames": names, "filterMode": "allow", "filterItems": names[:1500]}

    labels = _read("[toolsOnLabel, toolsFoundLabel, switchedOffLabel]", init, {})

    assert labels == [["1,500 of 4,000 on", "4,000 tools found", "2,500 switched off"]]
