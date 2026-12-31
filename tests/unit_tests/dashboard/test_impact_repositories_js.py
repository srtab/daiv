"""``impact-repositories.js``, the headings and the Order menu of the table on **Impact**, driven under node."""

from __future__ import annotations

from typing import Any

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

SOURCE = str(DAIV_DIR / "dashboard/static/dashboard/js/impact-repositories.js")

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { source, heading, sorted, picked } = JSON.parse(readFileSync(0, "utf8"));
const swaps = [], components = {};
const sandbox = {
  URLSearchParams, gettext: (text) => text,
  document: { addEventListener: (name, fn) => name === "alpine:init" && fn() },
  window: {
    location: { pathname: "/impact/", search: "?period=30d&sort=cost" },
    createResultsSwap: (id) => ({ swapResults: (url) => swaps.push([id, url]) }),
  },
  Alpine: { data: (name, make) => (components[name] = make) },
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(source, "utf8"), sandbox);

const table = components.impactRepositories();
const menu = { value: picked, dataset: { shown: "cost" } };
if (heading) table.press({ value: heading, closest: () => (sorted ? {} : null) });
if (picked) table.pick(menu);
process.stdout.write(JSON.stringify({ swaps, menu: menu.value }));
"""


def drive(**options: Any) -> dict[str, Any]:
    return run_node(HARNESS, options | {"source": SOURCE})


def test_a_heading_sorts_and_keeps_the_rest_of_the_address():
    assert drive(heading="now")["swaps"] == [["impact-repository-table", "/impact/?period=30d&sort=now"]]


def test_the_sorted_heading_changes_nothing():
    assert drive(heading="cost", sorted=True)["swaps"] == []


def test_the_menu_names_the_order_shown_until_the_sorted_table_arrives():
    result = drive(picked="people")

    assert result["swaps"] == [["impact-repository-table", "/impact/?period=30d&sort=people"]]
    assert result["menu"] == "cost"
