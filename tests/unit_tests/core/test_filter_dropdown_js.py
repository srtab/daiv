"""``filter-dropdown.js``'s find box, driven under node."""

from __future__ import annotations

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { source, labels, typed } = JSON.parse(readFileSync(0, "utf8"));
const window = {};
vm.runInNewContext(readFileSync(source, "utf8"), { window });
const items = labels.map((label) => ({ dataset: { label }, hidden: false }));
let focused = 0;
const input = { value: "", parentElement: { querySelectorAll: () => items }, focus: () => (focused += 1) };
const bar = { ...window.filterDropdown, $nextTick: (fn) => fn() };
const shown = () => items.filter((item) => !item.hidden).map((item) => item.dataset.label);
const found = typed.map((text) => { input.value = text; bar.find(input); return shown(); });
bar.startFind(input);
process.stdout.write(JSON.stringify({ found, reopened: shown(), value: input.value, focused }));
"""


def test_the_find_box_narrows_the_choices_and_opens_empty():
    result = run_node(
        HARNESS,
        {
            "source": str(DAIV_DIR / "core/static/core/js/filter-dropdown.js"),
            "labels": ["You", "Ana Reis", "Rui Costa"],
            "typed": [" REIS ", "u", "x"],
        },
    )

    assert result["found"] == [["Ana Reis"], ["You", "Rui Costa"], []]
    assert (result["reopened"], result["value"], result["focused"]) == (["You", "Ana Reis", "Rui Costa"], "", 1)
