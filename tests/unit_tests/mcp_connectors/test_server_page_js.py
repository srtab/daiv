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
