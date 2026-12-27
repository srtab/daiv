"""``plugin-page.js``, a plugin page's unsaved status, driven under node."""

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

SOURCES = [
    str(DAIV_DIR / "core" / "static" / "core" / "js" / "unsaved-edits.js"),
    str(DAIV_DIR / "plugins" / "static" / "plugins" / "js" / "follow.js"),
    str(DAIV_DIR / "plugins" / "static" / "plugins" / "js" / "plugin-page.js"),
]

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const components = {};
const focused = [];
const loads = [];
const toasts = [];
const radios = ["active", "on-demand", "disabled"].map((value) => ({
  name: "status", value, checked: value === "active", focus: () => focused.push(value),
  getAttribute: (name) => (name === "aria-invalid" && value === payload.invalid ? "true" : null),
}));
const pick = (value) => radios.forEach((radio) => (radio.checked = radio.value === value));
const form = Object.assign(new EventTarget(), { elements: radios, reset: () => pick("active") });
const held = Object.assign(new EventTarget(), { querySelector: () => (payload.heldInvalid ? {} : null) });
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
  showToast: (message, level) => toasts.push([level, message]),
  location: { pathname: "/dashboard/plugins/1/", search: "", hash: "#options", replace: (url) => loads.push(url) },
});
class FormData {
  *[Symbol.iterator]() {
    for (const radio of radios) if (radio.checked) yield [radio.name, radio.value];
  }
}
const answers = payload.answers;
const fetch = async () => {
  const answer = answers.shift();
  if (answer === "offline") throw new TypeError("Failed to fetch");
  return { status: 200, json: async () => answer };
};
const sandbox = {
  window, document, FormData, fetch, gettext: (text) => text,
  // Only the time between two questions is longer than a turn of the loop.
  setTimeout: (run, ms = 0) => setTimeout(run, ms && 1),
  Alpine: { data: (name, make) => (components[name] = make) },
};
vm.createContext(sandbox);
for (const source of payload.sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);

const root = new EventTarget();
const $nextTick = (run) => setTimeout(run);
const page = Object.assign(components.pluginPage(payload.state), { $el: root, $refs: { form, held }, $nextTick });
page.init();
const dirty = [];
const asked = [];
for (const step of payload.steps) {
  if (step.pick) {
    root.dispatchEvent(new Event("pointerdown"));
    pick(step.pick);
    root.dispatchEvent(new Event("change"));
  }
  if (step.discard) page.discard();
  if (step.wait) await new Promise((resolve) => setTimeout(resolve, 100));
  if (step.fillHeld) held.dispatchEvent(new Event("input"));
  if (step.submit) {
    const submitted = step.submit === "held" ? held : form;
    submitted.dispatchEvent(new Event("submit"));
    window.dispatchEvent(Object.defineProperty(new Event("submit"), "target", { value: submitted }));
  }
  if (step.leave) {
    const leaving = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(leaving);
    asked.push(leaving.defaultPrevented);
  }
  if (step.restored) window.dispatchEvent(Object.assign(new Event("pageshow"), { persisted: true }));
  await new Promise((resolve) => setTimeout(resolve));
  dirty.push(page.dirty);
}
const status = radios.find((radio) => radio.checked).value;
process.stdout.write(JSON.stringify({ dirty, status, focused, loads, asked, toasts, checking: page.checking }));
"""


RUNNING = {"status": "running"}
DONE = {"status": "done", "url": "/dashboard/plugins/1/refreshed/", "level": "success", "message": "Up to date."}


def _run(*steps, invalid=None, held_invalid=False, answers=(), **state):
    payload = {"sources": SOURCES, "steps": steps, "state": state, "invalid": invalid, "answers": answers}
    return run_node(HARNESS, payload | {"heldInvalid": held_invalid})


def test_discard_puts_the_stored_status_back():
    result = _run({"pick": "disabled"}, {"discard": True})

    assert result["dirty"] == [True, False]
    assert result["status"] == "active"
    assert result["focused"] == ["active"]
    assert result["loads"] == []


def test_discarding_a_refused_save_loads_the_stored_page():
    result = _run({"pick": "disabled"}, {"discard": True}, dirty=True)

    assert result["dirty"][0]
    assert result["loads"] == ["/dashboard/plugins/1/"]


def test_picking_the_stored_status_again_leaves_nothing_to_save():
    assert _run({"pick": "disabled"}, {"pick": "active"})["dirty"] == [True, False]


def test_a_page_restored_after_its_save_loads_again():
    assert _run({"pick": "disabled"}, {"submit": True}, {"restored": True})["loads"] == ["/dashboard/plugins/1/"]


def test_a_page_restored_with_unsaved_edits_keeps_them():
    result = _run({"pick": "disabled"}, {"restored": True})

    assert result["loads"] == []
    assert result["status"] == "disabled"


def test_leaving_asks_first_only_while_edits_are_unsaved():
    leave = {"leave": True}
    assert _run(leave, {"pick": "disabled"}, leave, {"discard": True}, leave)["asked"] == [False, True, False]
    assert _run({"pick": "disabled"}, {"submit": True}, leave)["asked"] == [False]
    assert _run({"discard": True}, leave, dirty=True)["asked"] == [False]


def test_a_refused_save_focuses_its_first_error():
    assert _run({}, dirty=True, invalid="on-demand")["focused"] == ["on-demand"]


def test_a_refresh_that_ends_opens_its_outcome():
    result = _run({"wait": True}, answers=[RUNNING, "offline", DONE], refreshUrl="/refresh/")

    assert result["loads"] == [DONE["url"]]
    assert result["toasts"] == []


def test_a_refresh_that_ends_leaves_unsaved_edits_on_the_page():
    result = _run({"pick": "disabled"}, {"wait": True}, answers=[RUNNING, DONE], refreshUrl="/refresh/")

    assert (result["loads"], result["toasts"]) == ([], [["success", "Up to date."]])
    assert not result["checking"]


def test_a_lost_connection_ends_the_wait():
    result = _run({"wait": True}, answers=["offline"] * 3, refreshUrl="/refresh/")

    assert result["toasts"] == [["error", "Couldn’t reach DAIV. Refresh again."]]
    assert not result["checking"]


def test_a_page_with_no_refresh_going_asks_nothing():
    assert not _run({})["checking"]


def test_a_refresh_that_ends_leaves_a_value_typed_for_the_held_update():
    result = _run({"fillHeld": True}, {"wait": True}, answers=[DONE], refreshUrl="/refresh/")

    assert (result["loads"], result["toasts"]) == ([], [["success", "Up to date."]])


def test_a_refresh_that_ends_does_not_cut_a_submit_short():
    result = _run({"submit": "held"}, {"wait": True}, answers=[DONE], refreshUrl="/refresh/")

    assert (result["loads"], result["toasts"]) == ([], [])


def test_leaving_asks_first_while_the_held_update_has_a_value_to_save():
    leave = {"leave": True}

    assert _run(leave, {"fillHeld": True}, leave)["asked"] == [False, True]
    assert _run(leave, held_invalid=True)["asked"] == [True]
    assert _run({"fillHeld": True}, {"submit": True}, leave)["asked"] == [True]
    assert _run({"fillHeld": True}, {"submit": "held"}, leave)["asked"] == [False]


def test_a_page_restored_after_its_held_update_was_sent_loads_again():
    assert _run({"submit": "held"}, {"restored": True})["loads"] == ["/dashboard/plugins/1/"]
