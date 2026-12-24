"""``unsaved-edits.js``, the edit tracking the pages with a save bar share, driven under node."""

import re

import pytest
from bs4 import BeautifulSoup

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR, iter_template_files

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
page.$refs = { form: { elements: [] } };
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

# A control is what a form reset would leave (`rendered`) and what it holds now; `bound` is what Alpine writes over it.
# As in Firefox, a detached form doesn't own a control that has a `form` attribute.
EARLY_HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { source, controls, steps } = JSON.parse(readFileSync(0, "utf8"));
const control = (spec) => ({
  ...spec, cloneNode: () => control(spec), removeAttribute(name) { delete this[name]; },
});
const elements = controls.map((spec) => control({ checked: false, ...spec }));
const resettable = () => ({
  elements: [],
  append(copy) { if (!copy.form) this.elements.push(copy); },
  reset() { for (const el of this.elements) Object.assign(el, el.rendered); },
});
const sandbox = {
  window: {}, setTimeout, document: { createElement: resettable },
  FormData: class { constructor(form) { return form.elements.map((el) => [el.name, el.value]); } },
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(source, "utf8"), sandbox);
const page = sandbox.window.unsavedEdits({ ignored: ["q"] });
page.$el = new EventTarget();
page.$refs = controls.length ? { form: { elements } } : {};
page._trackEdits();
for (const el of elements) Object.assign(el, el.bound);
const settled = () => new Promise((resolve) => setTimeout(resolve));
await settled();
const seen = [page.dirty];
for (const values of steps) {
  page.$el.dispatchEvent(new Event("focusin"));
  for (const el of elements) if (el.name in values) el.value = values[el.name];
  page.$el.dispatchEvent(new Event("input"));
  await settled();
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


def _dirty_when_started_with(*controls, steps=()) -> list[bool]:
    return run_node(EARLY_HARNESS, {"source": str(UNSAVED_EDITS_JS), "controls": controls, "steps": steps})


def test_an_edit_made_before_the_page_started_is_unsaved_until_it_is_undone():
    controls = (
        {"name": "timeout", "value": "777", "rendered": {"value": "600"}},
        {"name": "image", "value": "a", "rendered": {"value": "a"}},
    )

    steps = [{"image": "b"}, {"timeout": "600"}, {"image": "a"}]
    assert _dirty_when_started_with(*controls, steps=steps) == [True, True, True, False]


def test_a_control_outside_its_form_is_tracked():
    name = {"name": "name", "form": "schedule-form", "value": "saved", "rendered": {"value": "saved"}}

    assert _dirty_when_started_with(name, steps=[{"name": "typed"}, {"name": "saved"}]) == [False, True, False]


def test_a_page_without_a_form_starts_clean():
    assert _dirty_when_started_with(steps=[{}]) == [False, False]


def test_a_box_ticked_before_the_page_started_is_unsaved():
    box = {"name": "enabled", "value": "on", "checked": True, "rendered": {"checked": False}}

    assert _dirty_when_started_with(box) == [True]


@pytest.mark.parametrize(
    "control",
    [
        {"name": "scope", "value": "a", "rendered": {"value": "a"}},
        {"name": "model", "value": "typed", "rendered": {"value": ""}, "bound": {"value": "stored"}},
        {"name": "q", "value": "search", "rendered": {"value": ""}},
        {"name": "csrfmiddlewaretoken", "value": "t2", "rendered": {"value": "t1"}},
    ],
    ids=["untouched", "overwritten-by-alpine", "ignored", "bookkeeping"],
)
def test_a_control_that_holds_no_early_edit_leaves_the_page_clean(control):
    other = {"name": "other", "value": "x", "rendered": {"value": "x"}}

    assert _dirty_when_started_with(control, other, steps=[{"other": "y"}, {"other": "x"}]) == [False, True, False]


def test_every_template_loads_it_before_the_scripts_that_call_it():
    callers = {
        str(path.relative_to(path.parents[2]))
        for path in DAIV_DIR.glob("*/static/**/*.js")
        if path != UNSAVED_EDITS_JS and "window.unsavedEdits(" in path.read_text(encoding="utf-8")
    }
    loading = {}
    for path in iter_template_files():
        soup = BeautifulSoup(path.read_text(encoding="utf-8"), "html.parser")
        scripts = [
            match[1] for tag in soup.select("script[src]") if (match := re.search(r"static '([^']+)'", str(tag["src"])))
        ]
        if used := [scripts.index(script) for script in callers.intersection(scripts)]:
            before = scripts[: min(used)]
            loading[str(path.relative_to(DAIV_DIR))] = "core/js/unsaved-edits.js" in before

    assert len(loading) >= len(callers) > 0
    assert [template for template, loaded in loading.items() if not loaded] == []
