"""``unsaved-edits.js``, the edit tracking the pages with a save bar share, driven under node."""

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

UNSAVED_EDITS_JS = DAIV_DIR / "core" / "static" / "core" / "js" / "unsaved-edits.js"

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
let fields = payload.loaded;
const sandbox = { window: {}, setTimeout, FormData: class { constructor() { return fields; } } };
vm.createContext(sandbox);
vm.runInContext(readFileSync(payload.source, "utf8"), sandbox);
const page = sandbox.window.unsavedEdits({
  dirty: payload.dirty, ignored: ["q"], normalize: (name, value) => (name === "tags" ? value.toLowerCase() : value),
});
page.$el = new EventTarget();
page.$refs = { form: {} };
page._trackEdits();
const seen = [];
for (const [type, next] of payload.steps) {
  fields = next;
  page.$el.dispatchEvent(new Event(type));
  await new Promise((resolve) => setTimeout(resolve));
  seen.push(page.dirty);
}
process.stdout.write(JSON.stringify(seen));
"""

LOADED = [["csrfmiddlewaretoken", "t"], ["rows-TOTAL_FORMS", "1"], ["name", "saved"], ["tags", "a"], ["q", ""]]


def _with(**values: str) -> list[list[str]]:
    return [[name, values.get(name, value)] for name, value in LOADED]


def _dirty_after(*steps, dirty: bool = False) -> list[bool]:
    return run_node(HARNESS, {"source": str(UNSAVED_EDITS_JS), "loaded": LOADED, "steps": steps, "dirty": dirty})


@pytest.mark.parametrize("touch", ["pointerdown", "keydown", "focusin"])
@pytest.mark.parametrize("change", ["input", "change", "click", "keyup"])
def test_an_edit_is_unsaved_until_it_is_undone(touch, change):
    assert _dirty_after((touch, LOADED), (change, _with(name="edited")), (change, LOADED)) == [False, True, False]


def test_changes_before_the_first_touch_are_the_baseline():
    seeded = _with(name="seeded by a picker")
    assert _dirty_after(("click", seeded), ("keydown", seeded), ("input", seeded)) == [False, False, False]


def test_an_added_row_is_unsaved_until_it_is_removed():
    counted = _with(**{"rows-TOTAL_FORMS": "2"})
    added = [*counted, ["rows-1-name", ""]]
    assert _dirty_after(("focusin", LOADED), ("click", added), ("click", counted)) == [False, True, False]


@pytest.mark.parametrize("change", [{"q": "search"}, {"tags": "A"}], ids=["ignored", "normalized"])
def test_a_change_that_saves_nothing_new_is_not_an_edit(change):
    assert _dirty_after(("focusin", LOADED), ("input", _with(**change))) == [False, False]


def test_a_rejected_save_stays_unsaved_when_its_edits_are_undone():
    assert _dirty_after(("focusin", LOADED), ("input", LOADED), dirty=True) == [True, True]
