"""Behavioral tests for the toast stack in ``core/js/toasts.js``.

Driven under node with a small fake DOM and a virtual clock, because what matters is when each
toast leaves, which no template assertion sees.
"""

from __future__ import annotations

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

TOASTS_JS = DAIV_DIR / "core" / "static" / "core" / "js" / "toasts.js"
MOTION_JS = DAIV_DIR / "core" / "static" / "core" / "js" / "motion.js"

pytestmark = requires_node

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { src, motion, server, actions } = JSON.parse(readFileSync(0, "utf8"));

class El {
  constructor(tag, { cls = [], attrs = {}, children = [], text = "" } = {}) {
    this.tag = tag;
    this.classes = new Set(cls.filter(Boolean));
    this.attrs = { ...attrs };
    this.dataset = {};
    this.children = [];
    this.parent = null;
    this.listeners = {};
    this.style = { setProperty: (name, value) => { this.style[name] = value; } };
    this._text = text;
    this.classList = {
      add: (c) => this.classes.add(c),
      remove: (c) => this.classes.delete(c),
      contains: (c) => this.classes.has(c),
    };
    children.forEach((child) => this.append(child));
  }
  set textContent(value) { this._text = value; }
  get textContent() { return this._text || this.children.map((c) => c.textContent).join(""); }
  append(child) { child.parent = this; this.children.push(child); }
  remove() {
    if (!this.parent) return;
    this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent = null;
  }
  matches(selector) {
    if (selector.startsWith(".")) return this.classes.has(selector.slice(1));
    if (selector.startsWith("[")) return selector.slice(1, -1) in this.attrs;
    return false;
  }
  querySelector(selector) {
    for (const child of this.children) {
      if (child.matches(selector)) return child;
      const found = child.querySelector(selector);
      if (found) return found;
    }
    return null;
  }
  contains(node) {
    for (let n = node; n; n = n.parent) if (n === this) return true;
    return false;
  }
  addEventListener(name, cb) { (this.listeners[name] ||= []).push(cb); }
  fire(name, event = {}) { (this.listeners[name] || []).forEach((cb) => cb({ target: this, ...event })); }
  cloneNode() {
    const copy = new El(this.tag, { cls: [...this.classes], attrs: this.attrs, text: this._text });
    Object.assign(copy.dataset, this.dataset);
    this.children.forEach((c) => copy.append(c.cloneNode(true)));
    return copy;
  }
}

// What core/_toast.html renders.
const toast = (level, message) => {
  const el = new El("div", {
    cls: ["toast", level && `toast--${level}`],
    attrs: { "data-toast": "" },
    children: [
      new El("p", { cls: ["toast__message"], text: message }),
      new El("button", { cls: ["toast__close"], attrs: { "data-toast-close": "" } }),
      new El("span", { cls: ["toast__timer"] }),
    ],
  });
  el.dataset.level = level;
  return el;
};

const stack = new El("div", { attrs: { id: "messages" } });
const regions = { "toast-status": new El("div"), "toast-alerts": new El("div") };
const windowListeners = {};
const made = [];
for (const [level, message] of server) {
  const el = toast(level, message);
  stack.append(el);
  made.push(el);
}
const template = { content: { firstElementChild: toast("", "") } };

let now = 0;
let nextId = 1;
const timers = [];
const advance = (ms) => {
  const until = now + ms;
  for (;;) {
    const due = timers.filter((t) => !t.cancelled && t.at <= until).sort((a, b) => a.at - b.at || a.id - b.id)[0];
    if (!due) break;
    due.cancelled = true;
    now = due.at;
    due.cb();
  }
  now = until;
};

const sandbox = {
  Date: { now: () => now },
  setTimeout: (cb, ms = 0) => { const id = nextId++; timers.push({ id, at: now + ms, cb }); return id; },
  clearTimeout: (id) => { const t = timers.find((x) => x.id === id); if (t) t.cancelled = true; },
  // As the minified stylesheet serves `120ms`.
  getComputedStyle: () => ({ getPropertyValue: (name) => (name === "--motion-fast" ? ".12s" : "") }),
  addEventListener: (name, cb) => (windowListeners[name] ||= []).push(cb),
  document: {
    documentElement: {},
    createElement: (tag) => new El(tag),
    getElementById: (id) => (id === "messages" ? stack : id === "toast-template" ? template : regions[id] ?? null),
    querySelectorAll: (selector) =>
      selector === "#messages > [data-toast]" ? stack.children.filter((c) => "data-toast" in c.attrs) : [],
  },
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(readFileSync(motion, "utf8"), sandbox);
vm.runInContext(readFileSync(src, "utf8"), sandbox);

const shown = () => stack.children.map((c) => c.querySelector(".toast__message").textContent);
const snapshots = [];
for (const action of actions) {
  if ("advance" in action) advance(action.advance);
  else if (action.show) {
    sandbox.showToast(...action.show);
    made.push(stack.children.at(-1));
  } else if (action.close !== undefined) made[action.close].querySelector("[data-toast-close]").fire("click");
  else if (action.fire) {
    const [index, name, outside] = action.fire;
    made[index].fire(name, name === "focusout" ? { relatedTarget: outside ? null : made[index].children[1] } : {});
  } else if (action.load) (windowListeners.load || []).forEach((cb) => cb());
  else if (action.snapshot) snapshots.push(shown());
}

const read = (region) => regions[region].children.map((line) => line.textContent);
process.stdout.write(JSON.stringify({
  snapshots,
  shown: shown(),
  announced: { polite: read("toast-status"), assertive: read("toast-alerts") },
  toasts: made.map((el) => ({
    message: el.querySelector(".toast__message").textContent,
    classes: [...el.classes],
    timer: Boolean(el.querySelector(".toast__timer")),
    ttl: el.style["--toast-ttl"] ?? null,
  })),
}));
"""


def drive(actions=(), *, server=()):
    payload = {
        "src": str(TOASTS_JS),
        "motion": str(MOTION_JS),
        "server": [list(t) for t in server],
        "actions": list(actions),
    }
    return run_node(HARNESS, payload)


def test_an_error_stays_and_anything_else_leaves_after_five_seconds():
    state = drive(
        [{"advance": 4900}, {"snapshot": True}, {"advance": 300}], server=[("success", "Saved"), ("error", "Failed")]
    )

    assert state["snapshots"] == [["Saved", "Failed"]]
    assert state["shown"] == ["Failed"]
    assert [(t["timer"], t["ttl"]) for t in state["toasts"]] == [(True, "5000ms"), (False, None)]


def test_a_later_toast_keeps_its_own_five_seconds():
    """The server's messages used to take every toast in the stack down with them at 5s."""
    state = drive(
        [
            {"advance": 4500},
            {"show": ["Link copied", "success"]},
            {"advance": 1000},
            {"snapshot": True},
            {"advance": 4700},
        ],
        server=[("success", "Saved")],
    )

    assert state["snapshots"] == [["Link copied"]]
    assert state["shown"] == []


def test_a_shown_error_is_read_out_at_once_and_stays():
    state = drive([{"show": ["Couldn't reach GitLab", "error"]}, {"advance": 60000}])

    assert state["shown"] == ["Couldn't reach GitLab"]
    assert state["announced"] == {"polite": [], "assertive": ["Couldn't reach GitLab"]}
    assert "toast--error" in state["toasts"][0]["classes"]


def test_the_servers_toasts_are_read_out_only_once_the_page_has_loaded():
    """A live region's text at load is not announced, so it is appended after."""
    server = [("success", "Saved"), ("error", "Failed"), ("info", "Closed early")]
    state = drive([{"close": 2}, {"load": True}], server=server)

    assert drive(server=server)["announced"] == {"polite": [], "assertive": []}
    assert state["announced"] == {"polite": ["Saved"], "assertive": ["Failed"]}


def test_a_toast_that_leaves_takes_its_line_out_of_the_live_region():
    state = drive([{"show": ["Link copied", "success"]}, {"advance": 5200}])

    assert state["announced"] == {"polite": [], "assertive": []}


def test_hovering_holds_the_clock_and_leaving_resumes_what_was_left():
    state = drive([
        {"show": ["Saved", "success"]},
        {"advance": 4000},
        {"fire": [0, "mouseenter"]},
        {"advance": 10000},
        {"snapshot": True},
        {"fire": [0, "mouseleave"]},
        {"advance": 900},
        {"snapshot": True},
        {"advance": 300},
    ])

    assert state["snapshots"] == [["Saved"], ["Saved"]]
    assert state["shown"] == []


def test_focus_inside_holds_it_until_focus_leaves_the_toast():
    state = drive([
        {"show": ["Saved", "info"]},
        {"fire": [0, "focusin"]},
        {"fire": [0, "mouseenter"]},
        {"fire": [0, "mouseleave"]},
        {"fire": [0, "focusout"]},
        {"advance": 10000},
        {"snapshot": True},
        {"fire": [0, "focusout", True]},
        {"advance": 5200},
    ])

    assert state["snapshots"] == [["Saved"]]
    assert state["shown"] == []


def test_the_close_button_dismisses_after_the_exit_fade():
    state = drive([{"close": 0}, {"advance": 100}, {"snapshot": True}, {"advance": 30}], server=[("error", "Failed")])

    assert state["snapshots"] == [["Failed"]]
    assert "toast--leaving" in state["toasts"][0]["classes"]
    assert state["shown"] == []
