"""``skill-overview.js``: copying a skill's command, and saving its model, driven under node."""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

SOURCES = [
    str(DAIV_DIR / "core/static/core/js/fetch-html.js"),
    str(DAIV_DIR / "dashboard/static/dashboard/js/skill-overview.js"),
]
STORED = {"model": "openai:old", "thinkingLevel": "low"}

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { sources, stored, picked, answer, copies, focusOn } = JSON.parse(readFileSync(0, "utf8"));
const components = {}, toasts = [], requests = [], selections = [], copied = [];
let shown = "stored", focused = false, arrive;
const body = {}, elsewhere = {};
const fact = { querySelector: () => ({ focus: () => (focused = true) }) };
const picker = { dataset: { picker: JSON.stringify(stored) } };
const Alpine = {
  data: (name, make) => (components[name] = make),
  store: () => ({ copyText: async (text) => { copied.push(text); return copies; } }),
  $data: () => ({ setSelection: (...choice) => selections.push(choice) }),
};
const sandbox = {
  setTimeout: () => {},
  document: { addEventListener: (name, fn) => fn(), body, activeElement: focusOn === "elsewhere" ? elsewhere : body },
  window: { Alpine, showToast: (...toast) => toasts.push(toast) }, Alpine,
  FormData: class { fields = {}; set(name, value) { this.fields[name] = value; } },
  DOMParser: class { parseFromString(text) { return { getElementById: () => (text === "fact" ? fact : null) }; } },
  fetch: async (url, { method, body }) => {
    requests.push([method, url, body.fields]);
    await new Promise((resolve) => (arrive = resolve));
    if (answer === "offline") throw new TypeError("Failed to fetch");
    return { ok: answer !== "error", redirected: answer === "signed-out", text: async () => answer };
  },
};
vm.createContext(sandbox);
for (const source of sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);

const command = components.copyCommand("/demo");
await command.copy();

const model = components.skillModel("/skills/1/model/");
model.$root = {
  querySelector: (what) => (what === "[data-picker]" ? picker : { value: "token" }),
  replaceWith: () => (shown = "new"), contains: () => false,
};
const saves = picked.map((choice) => model.save(choice));
const savingMeanwhile = model.saving;
arrive?.();
await Promise.all(saves);
process.stdout.write(JSON.stringify({
  requests, toasts, selections, shown, focused, savingMeanwhile, saving: model.saving, copied, isCopied: command.copied,
}));
"""


def drive(*picked: tuple[str, str], answer: str = "fact", copies: bool = True, focus_on: str = "") -> dict[str, Any]:
    choices = [{"model": model, "thinking_level": level} for model, level in picked]
    payload = {"sources": SOURCES, "stored": STORED, "picked": choices, "answer": answer}
    return run_node(HARNESS, payload | {"copies": copies, "focusOn": focus_on})


def test_the_command_says_it_was_copied_only_when_it_was():
    assert (drive()["copied"], drive()["isCopied"]) == (["/demo"], True)
    assert drive(copies=False)["isCopied"] is False


def test_a_pick_is_saved_and_the_answer_takes_the_fact_s_place():
    result = drive(("openai:new", "low"))

    fields = {"csrfmiddlewaretoken": "token", "model": "openai:new", "thinking_level": "low"}
    assert result["requests"] == [["POST", "/skills/1/model/", fields]]
    assert (result["shown"], result["focused"], result["toasts"]) == ("new", True, [["Model saved.", "success"]])
    assert (result["savingMeanwhile"], result["saving"], result["selections"]) == (True, False, [])


def test_focus_the_person_moved_meanwhile_stays_there():
    assert drive(("openai:new", ""), focus_on="elsewhere")["focused"] is False


def test_closing_the_menu_on_the_same_choice_sends_nothing():
    result = drive(("openai:old", "low"))

    assert (result["requests"], result["toasts"]) == ([], [])


def test_a_second_pick_while_it_saves_sends_nothing_more():
    assert len(drive(("openai:new", ""), ("openai:other", ""))["requests"]) == 1


@pytest.mark.parametrize("answer", ["offline", "error", "signed-out", "no-fact"])
def test_one_that_did_not_save_goes_back_and_says_so(answer):
    result = drive(("openai:new", "high"), answer=answer)

    assert (result["shown"], result["selections"]) == ("stored", [["openai:old", "low"]])
    assert result["toasts"] == [["Couldn’t save. Check your connection and try again.", "error"]]
    assert result["saving"] is False
