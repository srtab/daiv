"""``plugin-page.js``, a plugin page's unsaved status, driven under node."""

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

SOURCES = [
    str(DAIV_DIR / "core" / "static" / "core" / "js" / "unsaved-edits.js"),
    str(DAIV_DIR / "plugins" / "static" / "plugins" / "js" / "plugin-page.js"),
]

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const components = {};
const focused = [];
const loads = [];
const radios = ["active", "on-demand", "disabled"].map((value) => ({
  name: "status", value, checked: value === "active", focus: () => focused.push(value),
}));
const pick = (value) => radios.forEach((radio) => (radio.checked = radio.value === value));
const form = Object.assign(new EventTarget(), { elements: radios, reset: () => pick("active") });
const document = {
  addEventListener: (type, start) => type === "alpine:init" && start(),
  createElement: () => {
    const elements = [];
    const reset = () => (elements[0].checked = elements[0].rendered);
    return { elements, append: (control) => elements.push(control), reset };
  },
};
for (const radio of radios) {
  const rendered = radio.checked;
  radio.cloneNode = () => ({ value: radio.value, checked: radio.checked, rendered, removeAttribute() {} });
}
const window = Object.assign(new EventTarget(), {
  location: { href: "/dashboard/plugins/1/", replace: (url) => loads.push(url) },
});
class FormData {
  *[Symbol.iterator]() {
    for (const radio of radios) if (radio.checked) yield [radio.name, radio.value];
  }
}
const sandbox = { window, document, FormData, setTimeout, Alpine: { data: (name, make) => (components[name] = make) } };
vm.createContext(sandbox);
for (const source of payload.sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);

const root = new EventTarget();
const page = Object.assign(components.pluginPage(), { $el: root, $refs: { form } });
page.init();
const dirty = [];
for (const step of payload.steps) {
  if (step.pick) {
    root.dispatchEvent(new Event("pointerdown"));
    pick(step.pick);
    root.dispatchEvent(new Event("change"));
  }
  if (step.discard) page.discard();
  if (step.submit) form.dispatchEvent(new Event("submit"));
  if (step.restored) window.dispatchEvent(Object.assign(new Event("pageshow"), { persisted: true }));
  await new Promise((resolve) => setTimeout(resolve));
  dirty.push(page.dirty);
}
const status = radios.find((radio) => radio.checked).value;
process.stdout.write(JSON.stringify({ dirty, status, focused, loads }));
"""


def _run(*steps):
    return run_node(HARNESS, {"sources": SOURCES, "steps": steps})


def test_discard_puts_the_stored_status_back():
    result = _run({"pick": "disabled"}, {"discard": True})

    assert result == {"dirty": [True, False], "status": "active", "focused": ["active"], "loads": []}


def test_picking_the_stored_status_again_leaves_nothing_to_save():
    assert _run({"pick": "disabled"}, {"pick": "active"})["dirty"] == [True, False]


def test_a_page_restored_after_its_save_loads_again():
    assert _run({"pick": "disabled"}, {"submit": True}, {"restored": True})["loads"] == ["/dashboard/plugins/1/"]


def test_a_page_restored_with_unsaved_edits_keeps_them():
    result = _run({"pick": "disabled"}, {"restored": True})

    assert result["loads"] == []
    assert result["status"] == "disabled"
