"""``plugin-install.js``, the pages that follow a fetch, driven under node."""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

PLUGIN_JS = DAIV_DIR / "plugins" / "static" / "plugins" / "js"
SOURCES = [str(PLUGIN_JS / name) for name in ("follow.js", "plugin-install.js")]
STARTED = {"source": "example.com/p", "status_url": "/fetches/1/", "cancel_url": "/fetches/1/cancel/"}
RUNNING = {"status": "running"}

# `answers` holds one answer per request: a body, "offline", "never", or `late`, a body the "answer" step lets through.
# The component wraps the objects it holds in proxies, as Alpine does.
HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { sources, component, args, answers, steps } = JSON.parse(readFileSync(0, "utf8"));
const requests = [], focused = [], announced = [], delays = [];
const ticks = [];
let visited = "";
let release;
const reactive = (value) =>
  value && typeof value === "object" && [Object, Array].includes(value.constructor)
    ? new Proxy(value, {
        get: (target, key, self) => reactive(Reflect.get(target, key, self)),
        set(target, key, next, self) {
          if (key === "announcement" && next && target[key] !== next) announced.push(next);
          return Reflect.set(target, key, next, self);
        },
      })
    : value;
const element = (name) => ({ focus: () => focused.push(name) });
const components = {};
const listeners = {};
const sandbox = {
  console, URLSearchParams, Promise, Object, Array,
  window: { addEventListener: (name, fn) => (listeners[name] = fn), removeEventListener() {},
    location: { assign: (url) => (visited = url) } },
  document: { addEventListener: (name, fn) => fn() },
  Alpine: { data: (name, make) => (components[name] = make) },
  FormData: class { get(name) { return name === "csrfmiddlewaretoken" ? "token" : "typed"; } },
  setTimeout: (fn, ms) => { delays.push(ms); ticks.push(fn); },
  setInterval: () => 1,
  clearInterval() {},
  fetch: async (url, { method = "GET" }) => {
    requests.push(`${method} ${url}`);
    const answer = method === "POST" && url.includes("cancel") ? null : answers.shift();
    if (answer === "offline") throw new TypeError("Failed to fetch");
    if (answer === "never") return new Promise(() => {});
    if (answer?.late) await new Promise((resolve) => (release = resolve));
    return { status: answer === null ? 204 : 200, json: async () => answer?.late ?? answer };
  },
};
vm.createContext(sandbox);
for (const source of sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);

const settle = () => new Promise((resolve) => setImmediate(resolve));
const raw = Object.defineProperties({}, Object.getOwnPropertyDescriptors(components[component](...args)));
const page = reactive(raw);
const elements = new Proxy({}, { get: (_, name) => element(name) });
const form = Object.assign(new (class Form {})(), { action: "/install/", querySelector: element, elements });
raw.$refs = { refusal: element("refusal"), submit: element("submit"), form };
raw.$root = form;
raw.$nextTick = (fn) => fn();
page.init();
const states = [];
const look = () => states.push({ fetching: page.fetching ?? page.installing, refusal: page.refusal,
  errors: page.errors ?? {}, progress: page.progress ?? "" });
for (const step of steps) {
  if (step === "tick") ticks.shift()?.();
  else if (step === "answer") release();
  else if (step === "restored") listeners.pageshow({ persisted: true });
  else page[step]();
  await settle();
  look();
}
process.stdout.write(JSON.stringify({ states, requests, focused, announced, delays, visited }));
"""


def drive(
    steps: list[str], answers: list[Any], *, component: str = "pluginSource", args: tuple[str, ...] = ("git",)
) -> dict:
    return run_node(
        HARNESS, {"sources": SOURCES, "component": component, "args": args, "answers": answers, "steps": steps}
    )


class TestSource:
    def test_follows_the_fetch_to_its_review(self):
        done = {"status": "done", "name": "hookify", "url": "/install/1/"}
        result = drive(["start", "tick", "tick"], [STARTED, RUNNING, done])
        assert result["requests"] == ["POST /install/", "GET /fetches/1/", "GET /fetches/1/"]
        assert result["states"][1] == {
            "fetching": True,
            "refusal": "",
            "errors": {},
            "progress": "Fetching example.com/p… 0 s",
        }
        assert result["announced"] == ["Fetching example.com/p", "hookify"]
        assert result["visited"] == "/install/1/"
        assert result["states"][-1]["fetching"]

    def test_a_second_submit_starts_nothing(self):
        assert drive(["start", "start"], ["never"])["requests"] == ["POST /install/"]

    def test_a_refusal_unlocks_the_form_and_takes_focus(self):
        result = drive(["start", "tick"], [STARTED, {"status": "refused", "refusal": "Not found."}])
        assert not result["states"][-1]["fetching"]
        assert result["states"][-1]["refusal"] == "Not found."
        assert result["focused"] == ["refusal"]
        assert result["visited"] == ""

    @pytest.mark.parametrize("answer", [{"refusal": "Not found."}, {"errors": {"url": "Enter a URL."}}])
    def test_a_new_fetch_drops_the_last_refusal(self, answer):
        state = drive(["start", "start"], [answer, "never"])["states"][-1]
        assert (state["fetching"], state["refusal"], state["errors"]) == (True, "", {})

    def test_a_refusal_before_the_fetch_needs_no_polling(self):
        result = drive(["start"], [{"refusal": "Use an https git repository URL."}])
        assert result["states"][-1]["refusal"] == "Use an https git repository URL."
        assert result["requests"] == ["POST /install/"]

    def test_a_field_error_takes_focus_to_its_field(self):
        result = drive(["start"], [{"errors": {"url": "Enter a URL."}}])
        assert result["states"][-1]["errors"] == {"url": "Enter a URL."}
        assert result["focused"] == ['[name="url"]']

    def test_two_field_errors_take_focus_to_the_first(self):
        result = drive(["start"], [{"errors": {"scope": "Choose who it’s for.", "url": "Enter a URL."}}])
        assert result["focused"] == ['[name="scope"]']

    def test_cancel_stops_the_worker_and_the_polling(self):
        result = drive(["start", "cancel", "tick"], [STARTED])
        assert result["requests"] == ["POST /install/", "POST /fetches/1/cancel/"]
        assert not result["states"][-1]["fetching"]
        assert result["focused"] == ["submit"]

    def test_cancel_before_the_fetch_started_still_stops_it(self):
        """The answer arrives after **Cancel**, and only then says what to cancel."""
        result = drive(["start", "cancel", "answer"], [{"late": STARTED}])
        assert result["requests"] == ["POST /install/", "POST /fetches/1/cancel/"]
        assert not result["states"][-1]["fetching"]

    def test_a_lost_connection_is_retried_before_it_is_reported(self):
        lost = "Couldn’t reach DAIV. Check your connection and fetch again."
        result = drive(["start", *["tick"] * 3], [STARTED, *["offline"] * 3])
        assert [state["refusal"] for state in result["states"]] == ["", "", "", lost]
        assert result["delays"] == [1000, 2000, 4000]
        assert not result["states"][-1]["fetching"]
        result = drive(["start", *["tick"] * 3], [STARTED, "offline", "offline", RUNNING])
        assert result["states"][-1]["fetching"]

    def test_a_lost_connection_reads_as_the_page_says(self):
        result = drive(["start"], ["offline"], args=("git", "", "Add it again."))
        assert result["states"][-1]["refusal"] == "Add it again."

    def test_a_refusal_it_opens_with_takes_focus(self):
        assert drive([], [], args=("git", "This review expired."))["focused"] == ["refusal"]

    def test_going_back_to_the_page_unlocks_it(self):
        done = {"status": "done", "name": "hookify", "url": "/install/1/"}
        result = drive(["start", "tick", "restored"], [STARTED, done])
        assert not result["states"][-1]["fetching"]


class TestReview:
    def test_opens_the_plugin_or_the_refusal_where_the_answer_says(self):
        for outcome in ({"status": "done", "url": "/done/"}, {"status": "refused", "refusal": "x", "url": "/done/"}):
            result = drive(["install", "tick", "tick"], [STARTED, RUNNING, outcome], component="pluginReview")
            assert result["visited"] == "/done/"
            assert result["states"][1]["fetching"]

    def test_an_option_without_its_value_unlocks_install_and_takes_focus(self):
        errors = {"option-token": "Enter a value.", "option-region": "Enter a value."}
        result = drive(["install", "install"], [{"errors": errors}, "never"], component="pluginReview")
        assert result["states"][0] == {"fetching": False, "refusal": "", "errors": errors, "progress": ""}
        assert result["focused"] == ["option-token"]
        assert result["states"][1]["errors"] == {}
        assert result["requests"] == ["POST /install/"] * 2

    def test_someone_who_may_not_install_goes_where_the_answer_says(self):
        result = drive(["install", "tick"], [{"refusal": "No.", "url": "/refused/"}], component="pluginReview")
        assert (result["visited"], result["requests"]) == ("/refused/", ["POST /install/"])

    def test_a_lost_connection_unlocks_install(self):
        result = drive(["install"], ["offline"], component="pluginReview")
        assert not result["states"][-1]["fetching"]
        assert result["states"][-1]["refusal"].startswith("Couldn’t reach DAIV.")
        assert result["focused"] == ["refusal"]
