"""``mcp-server-list.js``, the owner picker's URL building and navigation, driven under node."""

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

MCP_SERVER_LIST_JS = DAIV_DIR / "mcp_connectors" / "static" / "mcp_connectors" / "js" / "mcp-server-list.js"

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
let alpineInit;
const sandbox = {
  window: { location: { href: "" } },
  document: { addEventListener: (name, fn) => { if (name === "alpine:init") alpineInit = fn; } },
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(payload.source, "utf8"), sandbox);
const components = {};
sandbox.surfaceGroup = { join: () => () => {} };
sandbox.Alpine = { data: (name, factory) => { components[name] = factory; } };
alpineInit();
const { window } = sandbox;
let out;
if (payload.fn === "withOwner") out = window.withOwner(payload.kwargs.href, payload.kwargs.owner);
else {
  const picker = components.ownerPicker({ href: payload.kwargs.href });
  picker.init();
  const steps = payload.kwargs.steps;
  const opened = [];
  for (const [method, arg] of steps) {
    picker[method](arg);
    opened.push(picker.open);
  }
  out = { opened, href: window.location.href };
}
process.stdout.write(JSON.stringify(out));
"""


def _run(fn: str, **kwargs):
    return run_node(HARNESS, {"source": str(MCP_SERVER_LIST_JS), "fn": fn, "kwargs": kwargs})


def test_with_owner_sets_and_drops_page():
    assert _run("withOwner", href="/m/?q=a&page=3", owner="7") == "/m/?q=a&owner=7"


def test_with_owner_null_removes_it():
    assert _run("withOwner", href="/m/?owner=7&scope=global", owner=None) == "/m/?scope=global"


def test_with_owner_replaces_an_existing_owner():
    assert _run("withOwner", href="/m/?owner=7&page=2", owner="me") == "/m/?owner=me"


def test_toggle_flips_open():
    assert _run("picker", href="/m/", steps=[["toggle", None], ["toggle", None]])["opened"] == [True, False]


def test_pick_navigates_with_the_owner():
    result = _run("picker", href="/m/?q=a&page=2", steps=[["pick", "me"]])
    assert result["href"] == "/m/?q=a&owner=me"


def test_pick_null_clears_the_owner():
    assert _run("picker", href="/m/?owner=7", steps=[["pick", None]])["href"] == "/m/"


def test_add_user_navigates_with_the_users_id():
    result = _run("picker", href="/m/?page=2", steps=[["addUser", {"id": 42, "username": "x"}]])
    assert result["href"] == "/m/?owner=42"
