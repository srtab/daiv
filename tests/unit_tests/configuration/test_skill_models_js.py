"""``skill-models.js``, the unsaved edits of the Models tab, driven under node."""

from __future__ import annotations

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

SOURCE = str(DAIV_DIR / "configuration/static/configuration/js/skill-models.js")

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { source, dirty, leaving } = JSON.parse(readFileSync(0, "utf8"));
const components = {}, listeners = {};
const sandbox = {
  document: { addEventListener: (name, fn) => fn() },
  window: {
    unsavedEdits: (options) => ({ ...options, _trackEdits() { this.tracked = true; } }),
    addEventListener: (name, fn) => (listeners[name] = fn),
  },
  Alpine: { data: (name, make) => (components[name] = make) },
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(source, "utf8"), sandbox);
const page = components.skillModels({ dirty });
page.init();
page.leaving = leaving;
let asked = false;
listeners.beforeunload({ preventDefault: () => (asked = true) });
listeners.pageshow();
process.stdout.write(JSON.stringify({ asked, tracked: page.tracked, leaving: page.leaving }));
"""


@pytest.mark.parametrize(
    ("dirty", "leaving", "asked"),
    [(False, False, False), (True, False, True), (True, True, False)],
    ids=["nothing-changed", "changed", "saving-or-discarding"],
)
def test_the_browser_asks_only_when_edits_would_be_lost(dirty, leaving, asked):
    result = run_node(HARNESS, {"source": SOURCE, "dirty": dirty, "leaving": leaving})

    assert result == {"asked": asked, "tracked": True, "leaving": False}
