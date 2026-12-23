"""Behavioral tests for ``core/js/form-busy.js``, the busy state of a submit the server is still answering.

Driven under node with stub forms and a virtual clock, because what matters is which submits are
dropped and when the spinner shows, which no template assertion sees.
"""

from __future__ import annotations

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

FORM_BUSY_JS = DAIV_DIR / "core" / "static" / "core" / "js" / "form-busy.js"
MOTION_JS = DAIV_DIR / "core" / "static" / "core" / "js" / "motion.js"

pytestmark = requires_node

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { src, motion, form: spec, actions } = JSON.parse(readFileSync(0, "utf8"));

const node = (tag, attrs = {}) => ({
  tag,
  attrs: { ...attrs },
  setAttribute(name, value) { this.attrs[name] = String(value); },
  getAttribute(name) { return this.attrs[name] ?? null; },
  removeAttribute(name) { delete this.attrs[name]; },
  hasAttribute(name) { return name in this.attrs; },
  matches(selector) { return selector.split(",").some((s) => s.trim() === this.tag); },
});
const form = Object.assign(node("form", spec.attrs ?? {}), {
  method: spec.method ?? "post",
  target: spec.target ?? "",
});
const button = Object.assign(node("button"), { formMethod: spec.formMethod ?? "" });

let now = 0;
let nextId = 1;
const timers = [];
const advance = (ms) => {
  const until = now + ms;
  for (const t of timers.filter((x) => !x.cancelled && x.at <= until).sort((a, b) => a.at - b.at)) {
    t.cancelled = true;
    t.cb();
  }
  now = until;
};
const emitter = () => {
  const listeners = {};
  return {
    addEventListener: (name, cb) => (listeners[name] ||= []).push(cb),
    fire: (name, event) => (listeners[name] || []).forEach((cb) => cb(event)),
  };
};
const { addEventListener: on, fire } = emitter();
// Fires `name` as a cancelable event and returns whether a listener cancelled it.
const dispatch = (name, fields, blocked = false) => {
  fire(name, { ...fields, get defaultPrevented() { return blocked; }, preventDefault: () => { blocked = true; } });
  return blocked;
};

const sandbox = {
  setTimeout: (cb, ms = 0) => { const id = nextId++; timers.push({ id, at: now + ms, cb }); return id; },
  clearTimeout: (id) => { const t = timers.find((x) => x.id === id); if (t) t.cancelled = true; },
  // As the minified stylesheet serves `150ms`.
  getComputedStyle: () => ({ getPropertyValue: (name) => (name === "--loading-delay" ? ".15s" : "") }),
  document: { documentElement: {}, addEventListener: on },
  addEventListener: on,
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(readFileSync(motion, "utf8"), sandbox);
vm.runInContext(readFileSync(src, "utf8"), sandbox);

const parent = node("div");
const pending = [];
const prevented = [];
const snapshots = [];
const state = () => ({ form: { ...form.attrs }, button: { ...button.attrs } });
for (const action of actions) {
  if (action === "submit" || action === "handled-submit") {
    prevented.push(dispatch("submit", { target: form, submitter: button }, action === "handled-submit"));
  } else if (action.advance) advance(action.advance);
  else if (action === "restore") fire("pageshow", { persisted: true });
  else if (action.htmx) {
    // As htmx issues a request: `htmx:confirm` may drop it before any XHR exists.
    const dropped = dispatch("htmx:confirm", { detail: { elt: button, verb: action.htmx } });
    prevented.push(dropped);
    if (!dropped) {
      const xhr = emitter();
      dispatch("htmx:beforeRequest", { detail: { elt: button, xhr, requestConfig: {} } });
      pending.push(xhr);
    }
  } else if (action === "htmx-end") {
    const xhr = pending.shift();
    // A swap that replaced the button leaves only its parent's `htmx:afterRequest` reaching the document.
    fire("htmx:afterRequest", { detail: { elt: parent, xhr } });
    xhr.fire("loadend");
  } else if (action === "snapshot") snapshots.push(state());
}
process.stdout.write(JSON.stringify({ prevented, snapshots, ...state() }));
"""


def drive(actions, **form):
    payload = {"src": str(FORM_BUSY_JS), "motion": str(MOTION_JS), "form": form, "actions": list(actions)}
    return run_node(HARNESS, payload)


def test_the_first_submit_marks_the_form_and_its_spinner_waits_for_the_loading_delay():
    state = drive(["submit", {"advance": 140}, "snapshot", {"advance": 20}])

    assert state["prevented"] == [False]
    assert state["snapshots"][0] == {"form": {"aria-busy": "true"}, "button": {"aria-disabled": "true"}}
    assert state["button"] == {"aria-disabled": "true", "data-busy": ""}


def test_a_repeat_submit_is_dropped_while_the_server_answers():
    assert drive(["submit", {"advance": 300}, "submit", "submit"])["prevented"] == [False, True, True]


@pytest.mark.parametrize(
    ("submit", "form"),
    [
        ("handled-submit", {}),
        ("submit", {"method": "get"}),
        ("submit", {"target": "_blank"}),
        ("submit", {"attrs": {"data-no-busy": ""}}),
        ("submit", {"formMethod": "dialog"}),
    ],
    ids=["handles-its-own-submit", "get", "opens-elsewhere", "opted-out", "cancels-its-dialog"],
)
def test_forms_it_must_not_hold_are_left_alone(submit, form):
    state = drive([submit, {"advance": 300}, submit], **form)

    assert state["prevented"] == [submit == "handled-submit"] * 2
    assert state["form"] == form.get("attrs", {})
    assert state["button"] == {}


def test_a_page_restored_from_the_back_forward_cache_can_submit_again():
    state = drive(["submit", {"advance": 300}, "restore", "submit"])

    assert state["prevented"] == [False, False]
    assert state["button"] == {"aria-disabled": "true"}


def test_a_submit_that_never_leaves_the_page_lapses_so_the_form_can_submit_again():
    """A stopped load, a 204 or a download fires no event, so nothing else would ever release the form."""
    state = drive(["submit", {"advance": 9900}, "submit", {"advance": 200}, "snapshot", "submit"])

    assert state["prevented"] == [False, True, False]
    assert state["snapshots"][0] == {"form": {}, "button": {}}


def test_an_htmx_request_holds_its_button_until_its_request_ends_even_when_its_swap_replaced_it():
    state = drive([{"htmx": "post"}, {"advance": 200}, "snapshot", "htmx-end", {"advance": 200}])

    assert state["snapshots"][0]["button"] == {"aria-busy": "true", "aria-disabled": "true", "data-busy": ""}
    assert state["button"] == {}


def test_a_repeat_htmx_post_is_dropped_while_the_first_runs():
    state = drive([{"htmx": "post"}, {"htmx": "post"}, "htmx-end", {"htmx": "post"}])

    assert state["prevented"] == [False, True, False]


def test_a_repeat_htmx_get_still_runs():
    """A filter or search form sends its latest input; htmx queues it behind the request in flight."""
    assert drive([{"htmx": "get"}, {"htmx": "get"}])["prevented"] == [False, False]
