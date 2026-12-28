"""``skill-filters.js``, the Skills page's search and filters, driven under node."""

from __future__ import annotations

from typing import Any

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { sources, search, choices, steps } = JSON.parse(readFileSync(0, "utf8"));
const components = {}, documentListeners = {}, windowListeners = {}, swaps = [];
const matches = { textContent: "" };
let focused = 0, urlChanged;
const window = {
  location: { pathname: "/skills/", search },
  addEventListener: (name, fn) => (windowListeners[name] = fn),
  dispatchEvent: ({ type }) => windowListeners[type](),
  createResultsSwap: (id, options) => {
    urlChanged = options.onUrlChanged;
    return { swapResults: (url) => swaps.push(url) };
  },
};
const sandbox = {
  window, URLSearchParams, gettext: (text) => text, CSS: { escape: (text) => text },
  CustomEvent: class { constructor(type) { this.type = type; } },
  document: { addEventListener: (name, fn) => (documentListeners[name] = fn), getElementById: () => matches },
  Alpine: { data: (name, make) => (components[name] = make) },
};
vm.createContext(sandbox);
for (const source of sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);
documentListeners["alpine:init"]();

const bar = components.skillFilters();
bar.$root = { querySelector: (selector) => choices.find(([key, value]) =>
  selector === `[data-filter-key="${key}"][data-value="${value}"]`) ?? null };
bar.$refs = { search: { focus: () => (focused += 1) } };
bar.init();
const state = () => ({ q: bar.q, status: bar.status, owner: bar.owner });
const states = [state()];
for (const [step, ...args] of steps) {
  if (step === "type") { bar.q = args[0]; bar._apply(); }
  else if (step === "back") { window.location.search = args[0]; urlChanged(); }
  else if (step === "swapped") {
    const [id, textContent] = args;
    documentListeners["htmx:afterSwap"]({ target: { id, querySelector: () => ({ textContent }) } });
  }
  else bar[step](...args);
  states.push(state());
}
process.stdout.write(JSON.stringify({ states, swaps, focused, announced: matches.textContent }));
"""


def drive(steps: list[list[Any]], search: str = "") -> dict[str, Any]:
    sources = ["core/static/core/js/filter-dropdown.js", "skills/static/skills/js/skill-filters.js"]
    return run_node(
        HARNESS,
        {
            "sources": [str(DAIV_DIR / source) for source in sources],
            "search": search,
            "choices": [["status", "disabled"], ["owner", "me"]],
            "steps": steps,
        },
    )


def test_the_search_and_the_filters_combine_in_the_address():
    result = drive([["type", "deploy it"], ["pick", "status", "disabled"], ["pick", "owner", "me"]])

    assert result["swaps"] == [
        "/skills/?q=deploy+it",
        "/skills/?q=deploy+it&status=disabled",
        "/skills/?q=deploy+it&status=disabled&owner=me",
    ]


def test_the_address_sets_them_on_load_and_on_back():
    result = drive([["back", "?owner=me"]], search="?q=x&status=disabled")

    assert result["states"] == [{"q": "x", "status": "disabled", "owner": ""}, {"q": "", "status": "", "owner": "me"}]


def test_a_choice_the_page_does_not_offer_is_ignored():
    assert drive([], search="?status=nope&owner=7")["states"] == [{"q": "", "status": "", "owner": ""}]


def test_clearing_empties_all_and_goes_back_to_the_search():
    result = drive([["clearAll"]], search="?q=x&status=disabled&owner=me")

    assert result["states"][-1] == {"q": "", "status": "", "owner": ""}
    assert result["swaps"] == ["/skills/"]
    assert result["focused"] == 1


def test_a_swap_of_the_results_announces_how_many_match():
    assert drive([["swapped", "skill-results", "2 of 9 skills"]])["announced"] == "2 of 9 skills"
    assert drive([["swapped", "elsewhere", "2 of 9 skills"]])["announced"] == ""
