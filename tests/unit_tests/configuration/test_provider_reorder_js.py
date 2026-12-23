"""``provider-reorder.js``, driven under node."""

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

PROVIDER_REORDER_JS = DAIV_DIR / "configuration" / "static" / "configuration" / "js" / "provider-reorder.js"

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
let init, reorder, options;
const sandbox = {
  document: { addEventListener: (type, fn) => { init = fn; } },
  Alpine: { magic: (name, factory) => { reorder = factory(); } },
  Sortable: { create: (container, given) => { options = given; } },
  Event,
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(payload.source, "utf8"), sandbox);
init();
const inputs = [{ value: "20" }, { value: "10" }];
const events = [];
reorder({
  querySelectorAll: () => inputs.map((input) => ({ querySelector: () => input })),
  dispatchEvent: (event) => events.push([event.type, event.bubbles]),
}, null);
options.onEnd(payload.drop);
process.stdout.write(JSON.stringify({ order: inputs.map(({ value }) => value), events }));
"""


@pytest.mark.parametrize(
    ("drop", "expected"),
    [
        ({"oldIndex": 1, "newIndex": 0}, {"order": ["100", "110"], "events": [["change", True]]}),
        ({"oldIndex": 1, "newIndex": 1}, {"order": ["20", "10"], "events": []}),
    ],
    ids=["moved", "dropped-in-place"],
)
def test_only_a_move_is_an_edit(drop, expected):
    assert run_node(HARNESS, {"source": str(PROVIDER_REORDER_JS), "drop": drop}) == expected
