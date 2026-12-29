"""``marketplace-page.js``, a marketplace's search, the refresh its page follows and the review its rows
start, driven under node."""

from __future__ import annotations

from typing import Any

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { sources, search, answers, refreshUrl, refused, steps } = JSON.parse(readFileSync(0, "utf8"));
const components = {}, documentListeners = {}, swaps = [], loads = [], toasts = [];
const requests = [], focusedOn = [], announced = [], timers = new Set();
const matches = { textContent: "" };
let focused = 0, urlChanged;
const window = Object.assign(new EventTarget(), {
  location: { pathname: "/m/1/", search, replace: (url) => loads.push(url),
    assign: (url) => loads.push(url) },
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
  setInterval: () => { timers.add(timers.size); return timers.size - 1; },
  clearInterval: (timer) => timers.delete(timer),
  fetch: async (url, { method = "GET", body } = {}) => {
    requests.push(`${method} ${url}${url.includes("review") ? ` ${body}` : ""}`);
    if (url.includes("cancel")) return { status: 204 };
    const answer = answers.shift();
    if (answer === "never") return new Promise(() => {});
    if (answer === "offline") throw new TypeError("Failed to fetch");
    if (answer.submitted) submit("post");
    if (answer.replacedBy) { page.cancel(); page.review(answer.replacedBy); }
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
const element = (name) => ({ focus: () => focusedOn.push(name), scrollIntoView() {} });
const rows = ["a", "b"].map((entry) => ({
  dataset: { entry }, querySelector: (selector) => element(`${entry} ${selector}`),
}));
const page = new Proxy(components.marketplacePage(refreshUrl, refused), {
  set(target, key, value, self) {
    if (key === "announcement" && value) announced.push(value);
    return Reflect.set(target, key, value, self);
  },
});
page.$root = {
  dataset: { name: "team", reviewUrl: "/m/1/review/" },
  querySelector: () => ({ value: "token" }),
  querySelectorAll: () => rows,
};
page.$refs = { notice: element("notice") };
page.$nextTick = (run) => run();
page.init();
const states = [{ q: bar.q, category: bar.category }];
const reviews = [];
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
  else if (step === "review") { page.review(...args); page.$root = rows[0]; }
  else if (step === "cancel") page.cancel();
  else if (step === "restored") window.dispatchEvent(Object.assign(new Event("pageshow"), { persisted: true }));
  else bar[step](...args);
  // A row reads the page's state from its own, as Alpine merges them.
  bar.fetching = page.fetching;
  await new Promise((resolve) => setImmediate(resolve));
  reviews.push([page.fetching && page.fetchingEntry, page.refusedEntry, page.refusal]);
  states.push({ q: bar.q, category: bar.category });
}
process.stdout.write(JSON.stringify({
  states, swaps, focused, action, loads, toasts, announced: matches.textContent, checking: page.checking,
  reviews, requests, focusedOn, said: announced, timers: timers.size, hasNotice: page.hasNotice,
}));
"""

STARTED = {"source": "example.com/p", "status_url": "/fetches/1/", "cancel_url": "/fetches/1/cancel/"}
SWAPPED = ["swapped", "marketplace-results", "2 plugins"]
RUNNING = {"status": "running"}
DONE = {"status": "done", "url": "/m/1/refreshed/", "level": "success", "message": "Up to date."}


def drive(
    steps: list[list[Any]],
    *,
    search: str = "",
    refresh_url: str = "",
    answers: tuple = (),
    refused: dict[str, str] | None = None,
) -> dict[str, Any]:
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
            "refused": refused,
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

    def test_a_review_being_fetched_is_not_dropped(self):
        result = drive([["review", "a"], ["wait"]], refresh_url="/m/1/refresh/", answers=("never", DONE))
        assert result["loads"] == []
        assert result["toasts"] == [["success", "Up to date."]]
        assert not result["checking"]


class TestReview:
    def test_follows_the_fetch_to_its_review(self):
        done = {"status": "done", "name": "a", "url": "/install/1/"}
        result = drive([["review", "a"], ["wait"]], search="?q=x&page=2", answers=(STARTED, RUNNING, done))
        assert result["requests"] == [
            "POST /m/1/review/?q=x&page=2 csrfmiddlewaretoken=token&entry=a&name=team",
            "GET /fetches/1/",
            "GET /fetches/1/",
        ]
        assert result["loads"] == ["/install/1/"]
        assert result["said"] == ["Fetching a", "a"]
        assert result["focusedOn"] == ["a [data-cancel]"]
        assert result["reviews"][-1] == ["a", "", ""]

    def test_a_page_the_back_button_restores_is_unlocked(self):
        done = {"status": "done", "name": "a", "url": "/install/1/"}
        result = drive([["review", "a"], ["wait"], ["restored"]], answers=(STARTED, done))
        assert result["loads"] == ["/install/1/"]
        assert [fetching for fetching, _entry, _text in result["reviews"]] == ["a", "a", False]

    def test_a_second_review_starts_nothing(self):
        result = drive([["review", "a"], ["review", "b"]], answers=("never",))
        assert len(result["requests"]) == 1
        assert result["reviews"][-1][0] == "a"

    def test_cancel_puts_the_focus_back(self):
        result = drive([["review", "a"], ["cancel"], ["wait"]], answers=(STARTED, "never"))
        assert result["requests"][-1] == "POST /fetches/1/cancel/"
        assert result["focusedOn"] == ["a [data-cancel]", "a [data-review]"]
        assert result["reviews"][-1] == [False, "", ""]
        assert (result["loads"], result["timers"]) == ([], 0)

    def test_an_answer_that_comes_after_the_cancel_does_not_touch_the_next_review(self):
        for late in ({"status": "refused", "refusal": "Not found."}, {"status": "done", "name": "a", "url": "/a/"}):
            answers = (STARTED, late | {"replacedBy": "b"}, "never")
            result = drive([["review", "a"], ["wait"]], answers=answers)
            assert result["reviews"][-1] == ["b", "", ""]
            assert (result["loads"], result["timers"]) == ([], 1)

    def test_a_refusal_shows_in_its_row_until_the_next_review(self):
        refused = {"status": "refused", "refusal": "Not found."}
        result = drive([["review", "a"], ["wait"], ["review", "b"]], answers=(STARTED, refused, "never"))
        assert result["reviews"][1:] == [[False, "a", "Not found."], ["b", "", ""]]
        assert result["focusedOn"] == ["a [data-cancel]", "a [data-refusal]", "b [data-cancel]"]

    def test_a_lost_connection_says_to_review_again(self):
        result = drive([["review", "a"], ["wait"]], answers=("offline",))
        lost = "Couldn’t reach DAIV. Check your connection and select Review again."
        assert result["reviews"][-1] == [False, "a", lost]

    def test_new_results_end_the_fetch_and_drop_the_refusal(self):
        result = drive([["review", "a"], SWAPPED], answers=(STARTED, "never"))
        assert result["requests"][-1] == "POST /fetches/1/cancel/"
        assert result["reviews"][-1][0] is False
        assert drive([SWAPPED], refused={"entry": "a", "text": "Expired."})["reviews"] == [[False, "", ""]]

    def test_a_search_typed_just_before_it_does_not_run(self):
        result = drive([["review", "a"], ["type", "late"]], search="?q=x", answers=("never",))
        assert result["swaps"] == []
        assert result["states"][-1]["q"] == "x"

    def test_a_refused_install_takes_the_focus(self):
        result = drive([["wait"]], refused={"entry": "b", "text": "Expired."})
        assert (result["focusedOn"], result["hasNotice"]) == (["b [data-refusal]"], False)
        result = drive([["wait"], SWAPPED], refused={"entry": "", "text": "Expired."})
        assert (result["focusedOn"], result["hasNotice"]) == (["notice"], False)
