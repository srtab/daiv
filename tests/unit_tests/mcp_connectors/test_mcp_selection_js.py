"""``mcp-selection.js``, the Tools sheet's state the chat and the schedule page share, driven under node."""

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


def test_tools_label_uses_the_given_wording():
    body = """
const state = mcpSelection({ catalog: [], selected: null, labels: { tools: "ferramentas" } });
process.stdout.write(JSON.stringify(state.mcpToolsLabel({ synced: true, tools: 3, filtered: false })));
"""
    assert _run(body) == "3 ferramentas"
