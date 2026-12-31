"""``impact-accounts.js``, the switches and search of **Accounts that count**, driven under node."""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

SOURCES = [
    str(DAIV_DIR / "core/static/core/js/fetch-html.js"),
    str(DAIV_DIR / "dashboard/static/dashboard/js/impact-accounts.js"),
]

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { sources, answer, steps, kind, counted, moved } = JSON.parse(readFileSync(0, "utf8"));
const requests = [], toasts = [], swaps = [], components = {};
let shown = "before", loading = false, arrive;
const attributes = { "aria-checked": String(counted) };
const button = {
  id: "account-7", dataset: { url: "/accounts/7/", name: "Ada", kind }, closest: () => button,
  getAttribute: (name) => attributes[name], setAttribute: (name, value) => (attributes[name] = value),
  removeAttribute: (name) => delete attributes[name], focus: () => (focused = "switch"),
};
let focused = "none";
const lists = {
  classList: { contains: () => loading }, replaceChildren: (...parts) => (shown = parts.join("")),
  focus: () => (focused = "lists"),
};
const document = {
  activeElement: button, body: {}, addEventListener: (name, fn) => name === "alpine:init" && fn(),
  getElementById: (id) => (id === "account-lists" ? lists : moved ? button : null),
};
const sandbox = {
  document, URLSearchParams, setTimeout, gettext: (text) => text, htmx: {},
  interpolate: (text, values) => text.replace("%(name)s", values.name),
  window: {
    location: { pathname: "/accounts/", search: "?q=a&page=2" }, showToast: (...toast) => toasts.push(toast),
    createResultsSwap: () => ({ swapResults: (...swap) => swaps.push(swap) }),
  },
  Alpine: { data: (name, make) => (components[name] = make) },
  DOMParser: class { parseFromString(text) { return { body: { childNodes: [text] } }; } },
  fetch: async (url, { method, headers, body }) => {
    requests.push([method, url, headers["X-CSRFToken"], body.toString()]);
    await new Promise((resolve) => (arrive = resolve));
    if (answer === "offline") throw new TypeError("Failed to fetch");
    return { ok: answer !== "error", redirected: answer === "signed-out", text: async () => answer };
  },
};
vm.createContext(sandbox);
for (const source of sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);

const page = components.impactAccounts("token");
page.init();
const read = page.q;
for (const step of steps) {
  if (step === "press") page.press({ target: button });
  else if (step === "answer") arrive();
  else if (step === "other search") sandbox.window.location.search = "?q=b";
  else if (step === "next page") loading = true;
  else if (step === "next page shown") {
    loading = false;
    sandbox.window.location.search = "?q=a&page=3";
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  else { page.q = step; page.search(); }
  await new Promise((resolve) => setImmediate(resolve));
}
process.stdout.write(JSON.stringify({ requests, toasts, swaps, shown, focused, read, attributes }));
"""


def drive(steps: list[str], answer: str = "after", **options: Any) -> dict[str, Any]:
    payload = {"kind": "account", "counted": True, "moved": True} | options
    return run_node(HARNESS, payload | {"sources": SOURCES, "answer": answer, "steps": steps})


@pytest.mark.parametrize(
    ("kind", "counted", "text"),
    [
        ("account", True, "Ada is left out now, before and since DAIV."),
        ("account", False, "Ada counts now, before and since DAIV."),
        ("author", True, "Commits by Ada no longer count as added by people."),
        ("author", False, "Commits by Ada count as added by people now."),
    ],
)
def test_a_press_asks_for_the_other_state_and_shows_the_answer(kind, counted, text):
    result = drive(["press", "answer"], kind=kind, counted=counted)

    wanted = "counts=false" if counted else "counts=true"
    assert result["requests"] == [["POST", "/accounts/7/?q=a&page=2", "token", wanted]]
    assert result["shown"] == "after"
    assert result["focused"] == "switch"
    assert result["toasts"] == [[text, "success"]]


def test_the_lists_take_the_focus_when_the_account_is_not_on_the_page():
    assert drive(["press", "answer"], moved=False)["focused"] == "lists"


def test_a_press_while_it_saves_sends_nothing_more():
    assert len(drive(["press", "press", "answer"])["requests"]) == 1


@pytest.mark.parametrize("answer", ["offline", "error", "signed-out"])
@pytest.mark.parametrize(("counted", "state"), [(True, "still counts"), (False, "is still left out")])
def test_a_failed_save_leaves_the_switch_and_says_nothing_changed(answer, counted, state):
    result = drive(["press", "answer"], answer, counted=counted)

    assert (result["shown"], result["attributes"]) == ("before", {"aria-checked": str(counted).lower()})
    assert result["toasts"] == [[f"Couldn’t save. Nothing changed: Ada {state}.", "error"]]


def test_an_answer_for_an_earlier_search_is_fetched_again():
    result = drive(["press", "other search", "answer"])

    assert result["shown"] == "before"
    assert result["swaps"] == [["/accounts/?q=b", {"push": False}]]


def test_a_page_opened_while_it_saves_is_the_one_fetched_again():
    result = drive(["press", "next page", "answer", "next page shown"])

    assert result["shown"] == "before"
    assert result["swaps"] == [["/accounts/?q=a&page=3", {"push": False}]]
    assert result["toasts"] == [["Ada is left out now, before and since DAIV.", "success"]]


def test_a_search_leaves_the_page_number_out():
    result = drive([" ada b ", ""])

    assert result["read"] == "a"
    assert result["swaps"] == [["/accounts/?q=ada+b"], ["/accounts/"]]
