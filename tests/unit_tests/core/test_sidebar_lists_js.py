"""Behavioral tests for the `sidebarLists` Alpine store in ``core/js/sidebar-lists.js``.

Driven under node (stubbing Alpine, ``fetch``, timers, storage and the two list containers)
because the store's job is deciding when a fetched fragment may replace the rows already
shown, which no template assertion sees.
"""

from __future__ import annotations

import json
import re

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

SIDEBAR_LISTS_JS = DAIV_DIR / "core" / "static" / "core" / "js" / "sidebar-lists.js"

pytestmark = requires_node

LISTS = '<section data-testid="nav-sessions-group"><a data-row-key="s:a"></a><a data-row-key="s:b"></a></section>'
FRESH = '<section data-testid="nav-sessions-group"><a data-row-key="s:c"></a><a data-row-key="s:b"></a></section>'

HARNESS = r"""
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const { src, stored, scroll, jobs, responses, actions, html, glide, reduce, viewport, pinnedTo } = payload;
const stores = {};
const local = { ...stored };
const session = scroll === null || scroll === "blocked" ? {} : { "daiv.sidebar.scroll": String(scroll) };
if (jobs) session["daiv.sidebar.jobs"] = jobs;
const fetched = [];
const timers = new Map();
let clock = 0;
const frames = [];
const windowListeners = {};
let nextTimer = 1;
let focused = null;
const results = [];
const scrolledTo = [];

function makeContainer(name, html) {
  const { viewingSchedule } = payload;
  const dataset = { url: "/dashboard/sidebar/lists/", viewing: "thread-1", section: "schedules", viewingSchedule };
  const container = { name, dataset, rows: [], group: null };
  const scroller = { scrollTop: 300 };
  Object.defineProperty(container, "innerHTML", {
    get() { return this._html; },
    set(value) {
      this._html = value;
      scroller.scrollTop = 0;
      // Alpine shows the rows of an open fold from a microtask, and a hidden row takes no focus.
      let shown = false;
      queueMicrotask(() => { shown = true; });
      const grouped = value.match(/<section data-testid="nav-needs-you-group">.*?<\/section>/)?.[0] ?? "";
      this.group = grouped && {
        contains: (row) => row.group !== null,
        getBoundingClientRect: () => ({ top: 0, bottom: pinnedTo ?? 0 }),
      };
      this.rows = [...value.matchAll(/<\w+([^>]*data-row-key="[^"]+"[^>]*)>/g)].map(([, attrs], index) => {
        const key = attrs.match(/data-row-key="([^"]+)"/)[1];
        const state = attrs.match(/data-row-state="([^"]*)"/)?.[1];
        const dataset = state === undefined ? { rowKey: key } : { rowKey: key, rowState: state };
        const classes = new Set();
        const row = {
          dataset, classes, style: {}, group: grouped.includes(`"${key}"`) ? this.group : null,
          scrollIntoView: (options) => { scrolledTo.push([key, options]); },
          classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c) },
          getBoundingClientRect: () => ({ top: index * 30, bottom: index * 30 + 30 }),
          focus: () => {
            if (!shown) return;
            focused = `${name}:${key}`;
            scroller.scrollTop = index * 30;
          },
        };
        row.closest = (selector) => {
          if (selector === "[data-row-key]") return row;
          if (selector.includes("needs-you-group")) return row.group;
          return selector.includes("sidebar-lists") ? container : null;
        };
        return row;
      });
    },
  });
  container.querySelectorAll = () => container.rows;
  container.querySelector = () => container.group || null;
  container.checkVisibility = () => name === "persistent";
  scroller.getBoundingClientRect = () => ({ top: 0, bottom: viewport ?? 1000 });
  container.closest = (selector) => (selector === "[data-sidebar-scroll]" ? scroller : null);
  container.scroller = scroller;
  container.innerHTML = html;
  return container;
}

const containers = [makeContainer("persistent", html), makeContainer("sheet", "")];
const outside = { closest: () => null, focus: () => {} };

const documentElement = { dataset: {} };
const sandbox = {
  console: { warn: () => {} },
  document: {
    documentElement,
    activeElement: null,
    addEventListener: (name, cb) => { if (name === "alpine:init") cb(); },
    querySelector: () => containers[0],
    querySelectorAll: () => containers,
  },
  addEventListener: (name, cb) => { (windowListeners[name] ||= []).push(cb); },
  setTimeout: (cb, ms = 0) => { const id = nextTimer++; timers.set(id, { cb, due: clock + ms }); return id; },
  clearTimeout: (id) => { timers.delete(id); },
  requestAnimationFrame: (cb) => { frames.push(cb); },
  fetch: (url, init) => {
    fetched.push({ url: String(url), credentials: init?.credentials ?? null });
    const r = responses.shift() ?? { status: 200, body: "" };
    if (r.networkError) return Promise.reject(new TypeError("Failed to fetch"));
    return Promise.resolve({
      ok: r.status >= 200 && r.status < 300,
      redirected: Boolean(r.redirected),
      text: () => Promise.resolve(r.body),
    });
  },
  localStorage: {
    getItem: (k) => { if (stored === "blocked") throw new Error("SecurityError"); return local[k] ?? null; },
    setItem: (k, v) => { if (stored === "blocked") throw new Error("SecurityError"); local[k] = v; },
  },
  sessionStorage: {
    getItem: (k) => { if (scroll === "blocked") throw new Error("SecurityError"); return session[k] ?? null; },
    setItem: (k, v) => { if (scroll === "blocked") throw new Error("SecurityError"); session[k] = v; },
  },
  URLSearchParams,
};
sandbox.window = sandbox;
sandbox.cssTime = (name) => (name === "--motion-tint" ? 1600 : 0);
sandbox.matchMedia = (query) => ({ matches: Boolean(reduce) && query === "(prefers-reduced-motion: reduce)" });
const names = () => containers[0].rows
  .filter((r) => r.style.viewTransitionName)
  .map((r) => [r.dataset.rowKey, r.style.viewTransitionName]);
const glides = [];
let gliding = 0;
if (glide) {
  sandbox.document.startViewTransition = (update) => {
    const entry = { before: names(), root: !("gliding" in documentElement.dataset), overlapped: gliding > 0 };
    glides.push(entry);
    gliding++;
    const updated = Promise.resolve().then(update).then(() => { entry.after = names(); });
    // The glide itself runs on until the next frame.
    const finished = updated.then(() => new Promise((resolve) => frames.push(resolve))).finally(() => gliding--);
    return { ready: updated, updateCallbackDone: updated, finished };
  };
}
sandbox.getComputedStyle = () => ({ position: pinnedTo === null ? "static" : "sticky" });
sandbox.Alpine = {
  store: (name, value) => { stores[name] = value; value.init?.(); },
  nextTick: (cb) => { frames.push(cb); },
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(src, "utf8"), sandbox);
containers.forEach((c) => { c.scroller.scrollTop = 300; });

const lists = stores.sidebarLists;
const flush = async () => {
  for (;;) {
    for (let i = 0; i < 20; i++) await new Promise((resolve) => setImmediate(resolve));
    if (!frames.length) return;
    while (frames.length) frames.shift()();
  }
};
const advance = (ms) => {
  clock += ms;
  const due = [...timers].filter(([, timer]) => timer.due <= clock);
  due.forEach(([id]) => timers.delete(id));
  due.forEach(([, { cb }]) => cb());
};
const scroller = containers[0].scroller;
const rowOf = (key) => (key === "outside" ? outside : containers[0].rows.find((r) => r.dataset.rowKey === key));
for (const action of actions) {
  if (action === "refresh") lists.refresh();
  else if (action.more) lists.more(action.more);
  else if (action === "runs-changed") (windowListeners["daiv:runs-changed"] || []).forEach((cb) => cb());
  else if (action === "tick") advance(400);
  else if (action.advance) advance(action.advance);
  else if (action === "flush") await flush();
  else if (action.focus) sandbox.document.activeElement = rowOf(action.focus);
  else if (action.isOpen) results.push(lists.isOpen(...action.isOpen));
  else if (action.toggle) lists.toggle(...action.toggle);
  else if (action.jobsOpen) results.push(lists.jobsOpen(...action.jobsOpen));
  else if (action.toggleJobs) lists.toggleJobs(...action.toggleJobs, rowOf(action.button ?? "outside"));
  else if (action.restoreScroll) {
    lists.restoreScroll(scroller);
    results.push(scroller.scrollTop);
  } else if (action.saveScroll !== undefined) {
    scroller.scrollTop = action.saveScroll;
    lists.saveScroll(scroller);
  }
}

process.stdout.write(JSON.stringify({
  fetched,
  html: containers.map((c) => c.innerHTML),
  scrollTops: containers.map((c) => c.scroller.scrollTop),
  focused,
  results,
  scrolledTo,
  glides,
  names: names(),
  gliding: "gliding" in documentElement.dataset,
  tinted: containers.map((c) => c.rows.filter((r) => r.classes.has("nav-row--changed")).map((r) => r.dataset.rowKey)),
  limit: lists.limit,
  local,
  session,
}));
"""


def drive(
    actions,
    *,
    responses=(),
    stored=None,
    scroll=None,
    jobs=None,
    html=LISTS,
    glide=False,
    reduce=False,
    viewport=None,
    pinned_to=None,
    viewing_schedule="",
) -> dict:
    """``pinned_to`` pins the Needs you group, down to that height of the scroller."""
    payload = {
        "pinnedTo": pinned_to,
        "viewingSchedule": viewing_schedule,
        "glide": glide,
        "reduce": reduce,
        "viewport": viewport,
        "src": str(SIDEBAR_LISTS_JS),
        "actions": list(actions),
        "responses": list(responses),
        "stored": stored if stored is not None else {},
        "scroll": scroll,
        "jobs": jobs,
        "html": html,
    }
    return run_node(HARNESS, payload)


def ok(body=FRESH) -> dict:
    return {"status": 200, "body": body}


class TestExpandState:
    def test_the_server_default_holds_until_the_user_chooses(self):
        assert drive([{"isOpen": [5, True]}, {"isOpen": [5, False]}])["results"] == [True, False]

    def test_a_toggle_flips_and_is_remembered(self):
        state = drive([{"toggle": [5, True]}, {"isOpen": [5, True]}])

        assert state["results"] == [False]
        assert json.loads(state["local"]["daiv.sidebar.schedules"]) == {"5": False}

    def test_a_remembered_choice_beats_the_server_default(self):
        stored = {"daiv.sidebar.schedules": json.dumps({"5": True, "6": False})}

        assert drive([{"isOpen": [5, False]}, {"isOpen": [6, True]}], stored=stored)["results"] == [True, False]

    def test_unreadable_storage_falls_back_to_the_server_default(self):
        stored = {"daiv.sidebar.schedules": "not json"}

        assert drive([{"isOpen": [5, True]}], stored=stored)["results"] == [True]

    def test_blocked_storage_still_toggles_for_this_page(self):
        assert drive([{"toggle": [5, True]}, {"isOpen": [5, True]}], stored="blocked")["results"] == [False]


class TestJobFolds:
    def test_a_job_fold_is_closed_until_opened_and_remembered_for_the_tab(self):
        state = drive([{"jobsOpen": ["t1", False]}, {"toggleJobs": ["t1", False]}, {"jobsOpen": ["t1", False]}])

        assert state["results"] == [False, True]
        assert json.loads(state["session"]["daiv.sidebar.jobs"]) == {"t1": True}
        assert state["local"] == {}

    def test_a_remembered_fold_opens_on_the_next_page(self):
        jobs = json.dumps({"t1": True})

        assert drive([{"jobsOpen": ["t1", False]}, {"jobsOpen": ["t2", False]}], jobs=jobs)["results"] == [True, False]

    def test_the_viewed_fold_opens_despite_a_remembered_close(self):
        assert drive([{"jobsOpen": ["t1", True]}], jobs=json.dumps({"t1": False}))["results"] == [True]

    def test_the_viewed_fold_can_be_closed_on_its_page(self):
        """And the live refresh, which renders it open again, leaves it closed."""
        actions = [{"toggleJobs": ["t1", True]}, "refresh", "tick", "flush", {"jobsOpen": ["t1", True]}]
        state = drive(actions, responses=[ok()])

        assert state["results"] == [False]
        assert json.loads(state["session"]["daiv.sidebar.jobs"]) == {"t1": False}

    def test_a_fold_in_the_needs_you_group_is_kept_in_view(self):
        """Opening it unpins the group, which moves the button away from under the pointer."""
        html = '<section data-testid="nav-needs-you-group"><button data-row-key="jobs:n"></button></section>' + LISTS
        html = html.replace("</a></section>", '</a><button data-row-key="jobs:b"></button></section>')
        actions = [{"toggleJobs": ["n", False], "button": "jobs:n"}, {"toggleJobs": ["b", False], "button": "jobs:b"}]

        state = drive([*actions, "flush"], html=html)

        assert state["scrolledTo"] == [["jobs:n", {"block": "nearest"}]]

    def test_unreadable_storage_leaves_folds_closed(self):
        assert drive([{"jobsOpen": ["t1", False]}], jobs="not json")["results"] == [False]

    def test_blocked_storage_still_folds_for_this_page(self):
        actions = [{"toggleJobs": ["t1", False]}, {"jobsOpen": ["t1", False]}]
        actions += [{"toggleJobs": ["t1", False]}, {"jobsOpen": ["t1", False]}]

        assert drive(actions, scroll="blocked")["results"] == [True, False]


def test_the_sheet_starts_with_the_rows_the_server_rendered():
    assert drive([])["html"] == [LISTS, LISTS]


class TestRefresh:
    def test_runs_changing_refetches_the_lists_after_a_pause(self):
        waiting = drive(["runs-changed", "flush"])
        fired = drive(["runs-changed", "tick", "flush"], responses=[ok()])

        assert waiting["fetched"] == []
        assert fired["fetched"] == [
            {
                "url": "/dashboard/sidebar/lists/?viewing=thread-1&section=schedules&schedule=",
                "credentials": "same-origin",
            }
        ]

    def test_a_refresh_names_the_viewed_schedule(self):
        state = drive(["refresh", "tick", "flush"], responses=[ok()], viewing_schedule="1234")

        assert state["fetched"][0]["url"].endswith("&schedule=1234")

    def test_a_burst_of_refreshes_fetches_once(self):
        assert len(drive(["refresh", "refresh", "refresh", "tick", "flush"], responses=[ok()])["fetched"]) == 1

    def test_a_good_response_replaces_both_copies(self):
        assert drive(["refresh", "tick", "flush"], responses=[ok()])["html"] == [FRESH, FRESH]

    @pytest.mark.parametrize(
        "response",
        [
            {"status": 500, "body": FRESH},
            {"status": 200, "redirected": True, "body": "<form>Sign in</form>"},
            {"status": 200, "body": "<html><form>Sign in</form></html>"},
            {"networkError": True},
        ],
        ids=["server-error", "login-redirect", "not-the-lists", "offline"],
    )
    def test_a_failed_refresh_keeps_the_rows_shown(self, response):
        assert drive(["refresh", "tick", "flush"], responses=[response])["html"] == [LISTS, LISTS]

    def test_a_failed_refresh_does_not_stop_the_next_one(self):
        actions = ["refresh", "tick", "flush", "refresh", "tick", "flush"]
        state = drive(actions, responses=[{"networkError": True}, ok()])

        assert state["html"] == [FRESH, FRESH]

    def test_show_more_fetches_the_depth_the_server_offered_at_once(self):
        state = drive([{"more": 16}, "flush"], responses=[ok()])

        assert state["limit"] == 16
        assert [entry["url"] for entry in state["fetched"]] == [
            "/dashboard/sidebar/lists/?viewing=thread-1&section=schedules&schedule=&limit=16"
        ]

    def test_a_refresh_keeps_the_show_more_depth(self):
        state = drive([{"more": 16}, "flush", "refresh", "tick", "flush"], responses=[ok(), ok()])

        assert (
            state["fetched"][-1]["url"]
            == "/dashboard/sidebar/lists/?viewing=thread-1&section=schedules&schedule=&limit=16"
        )

    def test_fetches_never_overlap(self):
        """A call made while one is in flight runs after it, with the depth asked for last."""
        state = drive([{"more": 16}, {"more": 24}, "flush"], responses=[ok(), ok()])

        assert [entry["url"] for entry in state["fetched"]] == [
            "/dashboard/sidebar/lists/?viewing=thread-1&section=schedules&schedule=&limit=16",
            "/dashboard/sidebar/lists/?viewing=thread-1&section=schedules&schedule=&limit=24",
        ]

    def test_focus_on_a_row_follows_it_into_the_fresh_rows(self):
        state = drive([{"focus": "s:b"}, "refresh", "tick", "flush"], responses=[ok()])

        assert state["focused"] == "persistent:s:b"

    @pytest.mark.parametrize("glide", [False, True])
    def test_a_refresh_keeps_focus_on_a_fold_button_and_the_scroll_position(self, glide):
        html = LISTS.replace("</section>", '<button data-row-key="jobs:b"></button></section>')
        actions = [{"focus": "jobs:b"}, "refresh", "tick", "flush", "tick", "flush"]
        state = drive(actions, html=html, responses=[ok(html)], glide=glide)

        assert state["focused"] == "persistent:jobs:b"
        assert state["scrollTops"] == [300, 300]

    @pytest.mark.parametrize("key", ["nav-sessions-heading", "runs:7", "j:7"])
    def test_a_refresh_keeps_focus_on_a_heading_an_arrow_and_a_name(self, key):
        html = LISTS.replace("<a ", f'<a data-row-key="{key}"></a><a ', 1)
        state = drive([{"focus": key}, "refresh", "tick", "flush"], html=html, responses=[ok(html)])

        assert state["focused"] == f"persistent:{key}"

    @pytest.mark.parametrize("glide", [True, False])
    @pytest.mark.parametrize(
        ("grouped", "scrolled"),
        [
            pytest.param(True, [["s:a", {"block": "nearest"}]], id="leaves the group"),
            pytest.param(False, [], id="was covered already"),
        ],
    )
    def test_a_refresh_never_hides_the_focused_row_behind_the_pinned_group(self, grouped, scrolled, glide):
        row, sessions = '<a data-row-key="s:a"></a>', '<section data-testid="nav-sessions-group">{}</section>'
        after = NEEDS_YOU.format("") + sessions.format(row)
        before = NEEDS_YOU.format(row) + sessions.format("") if grouped else after
        actions = [{"focus": "s:a"}, "refresh", "tick", "flush", "tick", "flush"]
        state = drive(actions, html=before, responses=[ok(after)], glide=glide, pinned_to=60)

        assert state["focused"] == "persistent:s:a"
        assert state["scrolledTo"] == scrolled

    def test_focus_outside_the_lists_is_left_alone(self):
        assert drive([{"focus": "outside"}, "refresh", "tick", "flush"], responses=[ok()])["focused"] is None

    def test_the_lists_keep_their_scroll_position(self):
        assert drive(["refresh", "tick", "flush"], responses=[ok()])["scrollTops"] == [300, 300]


class TestScroll:
    def test_restores_the_tabs_last_position(self):
        assert drive([{"restoreScroll": True}], scroll=240)["results"] == [240]

    def test_without_a_saved_position_nothing_moves(self):
        assert drive([{"restoreScroll": True}])["results"] == [300]

    def test_saves_the_position_for_this_tab(self):
        assert drive([{"saveScroll": 180}])["session"] == {"daiv.sidebar.scroll": "180"}

    def test_blocked_storage_neither_restores_nor_throws(self):
        state = drive([{"restoreScroll": True}, {"saveScroll": 180}], scroll="blocked")

        assert state["results"] == [300]
        assert state["session"] == {}


LIVE = (
    '<section data-testid="nav-sessions-group">'
    '<a data-row-key="s:a" data-row-state="RUNNING|"></a><a data-row-key="s:b" data-row-state="RUNNING|"></a>'
    '<a data-row-key="more"></a></section>'
)
LIVE_FRESH = (
    '<section data-testid="nav-sessions-group">'
    '<a data-row-key="s:c" data-row-state="RUNNING|"></a><a data-row-key="s:b" data-row-state="FINISHED|"></a>'
    '<a data-row-key="s:a" data-row-state="RUNNING|"></a><a data-row-key="more"></a></section>'
)
NEEDS_YOU = '<section data-testid="nav-needs-you-group">{}</section>'
REFRESHED = ["runs-changed", "tick", "flush", "tick", "flush"]


class TestLiveChange:
    def test_a_schedules_arrow_glides_with_its_row(self):
        """It is drawn over the row from beside it, so unnamed it would stay behind while the row moves."""
        gliding = re.search(r'const GLIDING = "([^"]+)"', SIDEBAR_LISTS_JS.read_text(encoding="utf-8"))

        assert gliding and ".nav-schedule__toggle" in gliding.group(1).split(", ")

    def test_a_refresh_tints_the_rows_that_are_new_or_changed_state(self):
        state = drive(REFRESHED, html=LIVE, responses=[ok(LIVE_FRESH)])

        assert state["tinted"] == [["s:c", "s:b"], ["s:c", "s:b"]]

    def test_the_tint_goes_once_its_time_has_passed(self):
        """Left on, it would play again each time a closed fold shows the row."""
        state = drive([*REFRESHED, {"advance": 1600}], html=LIVE, responses=[ok(LIVE_FRESH)])

        assert state["tinted"] == [[], []]

    def test_rows_the_user_asked_for_with_show_more_are_not_tinted(self):
        state = drive([{"more": 16}, "flush"], html=LIVE, responses=[ok(LIVE_FRESH)])

        assert state["tinted"] == [[], []]

    def test_the_swap_glides_the_rows_shown_and_drops_their_names_after(self):
        state = drive(REFRESHED, html=LIVE, responses=[ok(LIVE_FRESH)], glide=True)

        named = lambda keys: [[key, "row-" + key.replace(":", "_")] for key in keys]  # noqa: E731
        assert state["glides"] == [
            {
                "before": named(["s:a", "s:b", "more"]),
                "after": named(["s:c", "s:b", "s:a", "more"]),
                "root": False,
                "overlapped": False,
            }
        ]
        assert (state["names"], state["gliding"]) == ([], False)
        assert state["html"] == [LIVE_FRESH, LIVE_FRESH]
        assert state["scrollTops"] == [300, 300]

    def test_a_row_scrolled_out_of_the_lists_is_not_named(self):
        """A named row is drawn above the page while it glides, so one clipped by the scroller would show over the
        rest of the sidebar."""
        state = drive(REFRESHED, html=LIVE, responses=[ok(LIVE_FRESH)], glide=True, viewport=60)

        assert [key for key, _ in state["glides"][0]["after"]] == ["s:c", "s:b"]

    @pytest.mark.parametrize(
        ("pinned_to", "named"), [(60, ["s:n", "s:b", "s:a"]), (None, ["s:n", "s:c", "s:b", "s:a"])]
    )
    def test_a_row_under_the_pinned_group_is_not_named(self, pinned_to, named):
        """It would glide over the group that hides it. The group's own row, at the same height, still glides."""
        before = NEEDS_YOU.format("") + LIVE
        after = NEEDS_YOU.format('<a data-row-key="s:n" data-row-state="FAILED|"></a>') + LIVE_FRESH
        state = drive(REFRESHED, html=before, responses=[ok(after)], glide=True, pinned_to=pinned_to)

        assert [key for key, _ in state["glides"][0]["after"] if key != "more"] == named

    def test_a_session_that_starts_to_need_the_user_glides_into_the_group(self):
        row = '<a data-row-key="s:a" data-row-state="{}|"></a>'
        sessions = '<section data-testid="nav-sessions-group">{}</section>'
        after = NEEDS_YOU.format(row.format("FAILED")) + sessions.format("")
        state = drive(REFRESHED, html=sessions.format(row.format("RUNNING")), responses=[ok(after)], glide=True)

        (glide,) = state["glides"]
        assert glide["before"] == glide["after"] == [["s:a", "row-s_a"]]

    def test_a_refresh_landing_mid_glide_waits_for_it_to_finish(self):
        """Starting a second transition would cut the first short, and its end would clear the names the second
        had just set, so the second would capture no rows to glide."""
        actions = ["runs-changed", "tick", "flush", "runs-changed", "tick", "flush", "tick", "flush"]
        state = drive(actions, html=LIVE, responses=[ok(LIVE_FRESH), ok(LIVE)], glide=True)

        assert [glide["overlapped"] for glide in state["glides"]] == [False, False]
        assert [key for key, _ in state["glides"][1]["before"]] == ["s:c", "s:b", "s:a", "more"]
        assert (state["html"], state["names"], state["gliding"]) == ([LIVE, LIVE], [], False)

    def test_reduced_motion_swaps_in_place_but_still_tints(self):
        state = drive(REFRESHED, html=LIVE, responses=[ok(LIVE_FRESH)], glide=True, reduce=True)

        assert (state["glides"], state["tinted"][0]) == ([], ["s:c", "s:b"])
