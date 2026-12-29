"""``skill-switch.js``, a skill's switch, driven under node."""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

SOURCES = [
    str(DAIV_DIR / "core/static/core/js/fetch-html.js"),
    str(DAIV_DIR / "skills/static/skills/js/skill-switch.js"),
]
FAILED = ["Couldn’t save. Check your connection and try again.", "error"]

# An answer is the ids of the parts its HTML holds, "offline", "error" or "signed-out". It arrives at the "answer" step.
HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { sources, asks, wanted, answer, onScreen, steps } = JSON.parse(readFileSync(0, "utf8"));
const requests = [], toasts = [], replaced = [], components = {};
let dialog = "closed", focused = null, arrive;
const document = {
  activeElement: "switch",
  addEventListener: (name, fn) => fn(),
  getElementById: (id) => onScreen.includes(id)
    ? { contains: (node) => node === "switch" && id === "row", replaceWith: (part) => replaced.push(part.id) } : null,
};
const part = (id) => ({ id, querySelector: () => ({ focus: () => (focused = id) }) });
const sandbox = {
  document, gettext: (text) => text, interpolate: (text, values) => text.replace("%(name)s", values.name),
  window: { location: { search: "?status=active" }, showToast: (...toast) => toasts.push(toast) },
  Alpine: { data: (name, make) => (components[name] = make) },
  FormData: class { get() { return wanted; } },
  DOMParser: class { parseFromString(ids) { return { querySelectorAll: () => ids.map(part) }; } },
  fetch: async (url, { method }) => {
    requests.push([method, url]);
    await new Promise((resolve) => (arrive = resolve));
    if (answer === "offline") throw new TypeError("Failed to fetch");
    return { ok: answer !== "error", redirected: answer === "signed-out", text: async () => answer };
  },
};
vm.createContext(sandbox);
for (const source of sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);

const item = components.skillSwitch("demo", asks);
item.$refs = {
  form: { action: "/skills/1/status/" },
  confirmDialog: { showModal: () => (dialog = "open"), close: () => (dialog = "closed") },
};
const states = [];
for (const step of steps) {
  if (step === "press") item.press();
  else if (step === "cancel") item.confirm({ submitter: { formMethod: "dialog" } });
  else if (step === "disable") item.confirm({ submitter: { formMethod: "post" }, preventDefault() {} });
  else arrive();
  await new Promise((resolve) => setImmediate(resolve));
  states.push([dialog, item.saving]);
}
process.stdout.write(JSON.stringify({ states, requests, toasts, replaced, focused }));
"""


def drive(
    steps: list[str],
    answer: Any = ("skill-summary", "row", "elsewhere"),
    *,
    asks: bool = False,
    wanted: str = "disabled",
) -> dict[str, Any]:
    payload = {"sources": SOURCES, "asks": asks, "wanted": wanted, "answer": answer, "steps": steps}
    return run_node(HARNESS, payload | {"onScreen": ["skill-summary", "row"]})


@pytest.mark.parametrize(("wanted", "text"), [("disabled", "demo is disabled."), ("active", "demo is active.")])
def test_a_press_saves_and_shows_what_changed_keeping_the_focus(wanted, text):
    result = drive(["press", "answer"], wanted=wanted)

    assert result["requests"] == [["POST", "/skills/1/status/?status=active"]]
    assert result["states"] == [["closed", True], ["closed", False]]
    assert result["replaced"] == ["skill-summary", "row"]
    assert result["focused"] == "row"
    assert result["toasts"] == [[text, "success"]]


def test_a_press_while_it_saves_sends_nothing_more():
    assert len(drive(["press", "press", "answer"])["requests"]) == 1


def test_one_that_asks_saves_only_once_confirmed():
    cancelled = drive(["press", "cancel"], asks=True)
    assert cancelled["states"][0] == ["open", False]
    assert (cancelled["requests"], cancelled["toasts"]) == ([], [])

    confirmed = drive(["press", "disable", "answer"], asks=True)
    assert confirmed["states"] == [["open", False], ["closed", True], ["closed", False]]
    assert len(confirmed["requests"]) == 1


@pytest.mark.parametrize("answer", ["offline", "error", "signed-out"])
def test_one_that_could_not_save_stays_as_it_was_and_says_so(answer):
    result = drive(["press", "answer"], answer)

    assert result["states"][-1] == ["closed", False]
    assert (result["replaced"], result["toasts"]) == ([], [FAILED])
