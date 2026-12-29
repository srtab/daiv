"""``marketplace-page.js``, a marketplace's search and the refresh its page follows, driven under node."""

from __future__ import annotations

from typing import Any

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { sources, search, answers, refreshUrl, steps } = JSON.parse(readFileSync(0, "utf8"));
const components = {}, documentListeners = {}, swaps = [], loads = [], toasts = [];
const matches = { textContent: "" };
let focused = 0, urlChanged;
const window = Object.assign(new EventTarget(), {
  location: { pathname: "/m/1/", search, replace: (url) => loads.push(url) },
  showToast: (message, level) => toasts.push([level, message]),
  createResultsSwap: (id, options) => {
    urlChanged = options.onUrlChanged;
    return { swapResults: (url) => swaps.push(url) };
  },
});
const submit = (formMethod) =>
  window.dispatchEvent(Object.assign(new Event("submit"), { submitter: { formMethod } }));
const sandbox = {
  window, URLSearchParams, CustomEvent, gettext: (text) => text, CSS: { escape: (text) => text },
  setTimeout: (run) => setTimeout(run, 1),
  fetch: async () => {
    const answer = answers.shift();
    if (answer === "offline") throw new TypeError("Failed to fetch");
    if (answer.submitted) submit("post");
    return { status: 200, json: async () => answer };
  },
  document: { addEventListener: (name, fn) => (documentListeners[name] = fn), getElementById: () => matches },
  Alpine: { data: (name, make) => (components[name] = make) },
};
vm.createContext(sandbox);
for (const source of sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);
documentListeners["alpine:init"]();

const bar = components.marketplaceFilters();
bar.$root = { querySelector: (selector) => (selector.includes('[data-value="database"]') ? {} : null) };
bar.$refs = { search: { focus: () => (focused += 1) } };
bar.init();
const page = components.marketplacePage(refreshUrl);
page.init();
const states = [{ q: bar.q, category: bar.category }];
let action = "";
for (const [step, ...args] of steps) {
  if (step === "type") { bar.q = args[0]; bar._apply(); }
  else if (step === "back") { window.location.search = args[0]; urlChanged(); }
  else if (step === "submit") submit(...args);
  else if (step === "swapped") {
    const [id, textContent] = args;
    documentListeners["htmx:afterSwap"]({ target: { id, querySelector: () => ({ textContent }) } });
  } else if (step === "refresh") {
    const form = { action: args[0] };
    page.keepSearch(form);
    action = form.action;
  } else if (step === "wait") await new Promise((resolve) => setTimeout(resolve, 100));
  else bar[step](...args);
  states.push({ q: bar.q, category: bar.category });
}
process.stdout.write(JSON.stringify({
  states, swaps, focused, action, loads, toasts, announced: matches.textContent, checking: page.checking,
}));
"""

RUNNING = {"status": "running"}
DONE = {"status": "done", "url": "/m/1/refreshed/", "level": "success", "message": "Up to date."}


def drive(steps: list[list[Any]], *, search: str = "", refresh_url: str = "", answers: tuple = ()) -> dict[str, Any]:
    sources = [
        "core/static/core/js/filter-dropdown.js",
        "plugins/static/plugins/js/follow.js",
        "plugins/static/plugins/js/marketplace-page.js",
    ]
    return run_node(
        HARNESS,
        {
            "sources": [str(DAIV_DIR / source) for source in sources],
            "search": search,
            "answers": answers,
            "refreshUrl": refresh_url,
            "steps": steps,
        },
    )


class TestSearch:
    def test_the_search_and_the_category_combine_in_the_address(self):
        result = drive([["type", "sql tools"], ["pick", "category", "database"], ["clearAll"]])
        assert result["swaps"] == ["/m/1/?q=sql+tools", "/m/1/?q=sql+tools&category=database", "/m/1/"]
        assert result["focused"] == 1

    def test_the_address_sets_them_on_load_and_on_back(self):
        result = drive([["back", "?q=y"]], search="?q=x&category=database")
        assert result["states"] == [{"q": "x", "category": "database"}, {"q": "y", "category": ""}]

    def test_a_category_the_marketplace_does_not_have_is_ignored(self):
        assert drive([], search="?category=nope")["states"] == [{"q": "", "category": ""}]

    def test_announces_how_many_match(self):
        result = drive([["swapped", "marketplace-results", "\n 3 of 120 plugins "], ["swapped", "other", "no"]])
        assert result["announced"] == "3 of 120 plugins"


class TestRefresh:
    def test_opens_where_the_refresh_ended_at_the_search_it_has(self):
        result = drive([["wait"]], search="?q=x&page=2", refresh_url="/m/1/refresh/", answers=(RUNNING, DONE))
        assert result["loads"] == ["/m/1/refreshed/?q=x&page=2"]

    def test_a_lost_connection_lets_the_admin_refresh_again(self):
        result = drive([["wait"]], refresh_url="/m/1/refresh/", answers=("offline",) * 3)
        assert result["toasts"] == [["error", "Couldn’t reach DAIV. Refresh again."]]
        assert not result["checking"]

    def test_a_page_the_admin_leaves_by_a_form_loads_nothing(self):
        assert drive([["submit", "post"], ["wait"]], refresh_url="/r/", answers=(DONE,))["loads"] == []
        assert drive([["submit", "dialog"], ["wait"]], refresh_url="/r/", answers=(DONE,))["loads"] != []

    def test_a_form_sent_while_daiv_answers_is_not_interrupted(self):
        assert drive([["wait"]], refresh_url="/r/", answers=(DONE | {"submitted": True},))["loads"] == []

    def test_a_page_with_no_refresh_going_asks_nothing(self):
        result = drive([["wait"]])
        assert (result["checking"], result["toasts"], result["loads"]) == (False, [], [])

    def test_the_form_sends_the_search_as_it_is_now(self):
        assert drive([["refresh", "/m/1/refresh/?q=old"]], search="?q=new")["action"] == "/m/1/refresh/?q=new"
