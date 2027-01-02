"""Drive the shared repository picker's real Alpine state under Node."""

from __future__ import annotations

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

PROMPT_BOX_JS = DAIV_DIR / "sessions/static/sessions/js/prompt-box.js"

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { src, args, actions, rootRect } = JSON.parse(readFileSync(0, "utf8"));
const components = {};
const listeners = {};
const requests = [];
const filterRequests = [];
const changes = [];
const observations = [];
const focused = [];
const frames = [];
const input = (name) => ({
  value: "", attributes: {},
  focus() { focused.push(name); },
  setAttribute(name, value) { this.attributes[name] = value; },
});
const refs = {
  repoSearch: input("repoSearch"), branchSearch: input("branchSearch"), repoFilters: input("repoFilters"),
  repoPickerList: { innerHTML: "", scrollTop: 0 },
  branchPickerList: { innerHTML: "", scrollTop: 0 },
};
const sentinel = {
  matches: (selector) => selector === "[data-picker-sentinel]",
  replaceWith() {},
};
const sandbox = {
  document: { addEventListener: (name, cb) => { if (name === "alpine:init") cb(); } },
  surfaceGroup: { join: () => () => {} },
  pickerError: { showIn: (list) => { list.innerHTML = "error"; }, row: () => ({}) },
  setTimeout: () => 1, clearTimeout() {},
  requestAnimationFrame: (cb) => frames.push(cb),
  CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init.detail; } },
  dispatchEvent: (event) => changes.push(event.detail),
  htmx: {
    process() {},
    trigger: (target, event) => target === refs.repoFilters ? filterRequests.push(event) : requests.push({
      picker: target === refs.repoSearch ? "repo" : "branch",
      query: target.value,
      url: target.attributes["hx-get"] || "",
      event,
    }),
  },
};
sandbox.window = sandbox;
sandbox.Alpine = { data: (name, factory) => { components[name] = factory; } };
vm.createContext(sandbox);
vm.runInContext(readFileSync(src, "utf8"), sandbox);
const picker = components.promptBox(args);
picker.$refs = refs;
picker.$nextTick = (cb) => cb();
picker.$el = { addEventListener: (name, cb) => { listeners[name] = cb; } };
picker.$root = { getBoundingClientRect: () => rootRect };
picker.init();

for (const [method, ...params] of actions) {
  if (method === "search") refs.repoSearch.value = params[0];
  else if (method === "loaded") {
    refs.repoPickerList.innerHTML = params[0] || "<ul>repositories</ul>";
    listeners["htmx:afterSwap"]({ target: refs.repoPickerList });
  } else if (method === "scroll") refs.repoPickerList.scrollTop = params[0];
  else if (method === "set") picker[params[0]] = params[1];
  else if (method === "frame") frames.splice(0).forEach((cb) => cb());
  else if (method === "event") {
    listeners[params[0]]({ target: params[1] === "sentinel" ? sentinel : refs[params[1]] });
  } else if (method === "observe") {
    const [name, ...values] = params;
    observations.push(picker[name]?.(...values) ?? null);
  } else if (method === "openFor") picker.openRepoPicker(null, () => observations.push(`${params[0]} closed`));
  else picker[method](...params.map((p) => p?.rect ? { getBoundingClientRect: () => p.rect } : p));
}
process.stdout.write(JSON.stringify({
  repos: picker.repos, popover: picker.popover, editingIndex: picker.editingIndex, conflictIndex: picker.conflictIndex,
  repoLoading: picker.repoLoading, conflictMessage: picker.conflictMessage,
  query: refs.repoSearch.value, results: refs.repoPickerList.innerHTML,
  scrollTop: refs.repoPickerList.scrollTop, requests, changes, observations, filterRequests,
  selectAllRow: picker.selectAllRow, selectAllNote: picker.selectAllNote, selectAllData: picker.selectAllData,
  language: picker.language, topic: picker.topic, filterMenu: picker.filterMenu,
  focused, branchAnchor: picker.branchAnchor, maxRepos: picker.maxRepos, showMain: picker.showMain,
}));
"""


def _select_all(total: int, slugs: list[str], matching_selected: list[str] | None = None) -> dict:
    return {
        "total": total,
        "candidates": [{"slug": slug, "default_branch": "main"} for slug in slugs],
        "matching_selected": matching_selected or [],
    }


def drive(actions: list[list], **overrides) -> dict:
    return run_node(
        HARNESS,
        {
            "src": str(PROMPT_BOX_JS),
            "args": {"maxRepos": 20, "onChangeEvent": "repos-changed", **overrides},
            "actions": actions,
            "rootRect": {"top": 100, "right": 700},
        },
    )


def test_multiple_additions_keep_the_picker_open_and_publish_each_selection():
    state = drive([["openRepoPicker"], ["loaded"], ["setRepo", "acme/api", "main"], ["setRepo", "acme/web", "dev"]])

    assert state["popover"] == "repo"
    assert state["repos"] == [{"slug": "acme/api", "ref": "main"}, {"slug": "acme/web", "ref": "dev"}]
    assert state["changes"] == [
        {"repos": [{"repo_id": "acme/api", "ref": "main"}]},
        {"repos": [{"repo_id": "acme/api", "ref": "main"}, {"repo_id": "acme/web", "ref": "dev"}]},
    ]


def test_reopening_keeps_search_results_and_scroll_without_another_request():
    state = drive([
        ["openRepoPicker"],
        ["search", "acme"],
        ["loaded", "<ul>three pages of acme repositories</ul>"],
        ["scroll", 220],
        ["setRepo", "acme/api", "main"],
        ["closePopover"],
        ["openRepoPicker"],
    ])

    assert state["query"] == "acme"
    assert state["results"] == "<ul>three pages of acme repositories</ul>"
    assert state["scrollTop"] == 220
    assert state["repoLoading"] is False
    assert len(state["requests"]) == 1


def test_reopening_during_an_inflight_request_does_not_start_another():
    state = drive([["openRepoPicker"], ["closePopover"], ["openRepoPicker"]])

    assert state["repoLoading"] is True
    assert len(state["requests"]) == 1


@pytest.mark.parametrize("event", ["htmx:sendError", "htmx:responseError"])
def test_failed_search_retries_on_reopen_without_clearing_the_query(event):
    state = drive([
        ["openRepoPicker"],
        ["search", "acme"],
        ["event", event, "repoSearch"],
        ["closePopover"],
        ["openRepoPicker"],
    ])

    assert state["query"] == "acme"
    assert state["requests"][-1]["query"] == "acme"
    assert len(state["requests"]) == 2
    assert state["repoLoading"] is True


def test_failed_pagination_retries_the_current_search_on_reopen():
    state = drive([
        ["openRepoPicker"],
        ["search", "acme"],
        ["loaded"],
        ["event", "htmx:responseError", "sentinel"],
        ["closePopover"],
        ["openRepoPicker"],
    ])

    assert len(state["requests"]) == 2
    assert state["requests"][-1]["query"] == "acme"


def test_reselecting_the_same_repository_and_branch_does_not_interrupt_adding():
    state = drive([["openRepoPicker"], ["loaded"], ["setRepo", "acme/api", "main"], ["setRepo", "acme/api", "main"]])

    assert state["popover"] == "repo"
    assert state["repos"] == [{"slug": "acme/api", "ref": "main"}]
    assert len(state["changes"]) == 1


def test_reaching_the_limit_keeps_the_picker_open_and_blocks_further_additions():
    state = drive(
        [
            ["openRepoPicker"],
            ["setRepo", "acme/api", "main"],
            ["setRepo", "acme/web", "main"],
            ["setRepo", "acme/extra", "main"],
            ["observe", "canSelectRepo", "acme/extra", "main"],
        ],
        maxRepos=2,
    )

    assert state["popover"] == "repo"
    assert state["repos"] == [{"slug": "acme/api", "ref": "main"}, {"slug": "acme/web", "ref": "main"}]
    assert len(state["changes"]) == 2
    assert state["observations"] == [False]


def test_applying_a_higher_limit_reopens_adding_and_hides_main():
    state = drive(
        [
            ["observe", "canSelectRepo", "acme/extra", "main"],
            ["applyLimits", {"maxRepos": 20, "uniqueRepos": False, "showMain": False}],
            ["observe", "canSelectRepo", "acme/extra", "main"],
        ],
        maxRepos=2,
        initialRepos=[{"repo_id": "acme/api", "ref": "main"}, {"repo_id": "acme/web", "ref": "main"}],
    )

    assert state["observations"] == [False, True]
    assert state["maxRepos"] == 20
    assert state["showMain"] is False


def test_unique_repositories_follow_the_applied_limits():
    initial = [{"repo_id": "acme/api", "ref": "main"}]
    relaxed = drive(
        [
            ["applyLimits", {"maxRepos": 20, "uniqueRepos": False, "showMain": False}],
            ["openRepoPicker"],
            ["setRepo", "acme/api", "dev"],
        ],
        uniqueRepos=True,
        initialRepos=initial,
    )
    refused = drive(
        [
            ["applyLimits", {"maxRepos": 5, "uniqueRepos": True, "showMain": True}],
            ["openRepoPicker"],
            ["setRepo", "acme/api", "dev"],
        ],
        uniqueRepos=False,
        initialRepos=initial,
    )

    assert relaxed["repos"] == [{"slug": "acme/api", "ref": "main"}, {"slug": "acme/api", "ref": "dev"}]
    assert refused["repos"] == [{"slug": "acme/api", "ref": "main"}]
    assert refused["conflictIndex"] == 0
    assert refused["showMain"] is True


def test_single_repository_choice_still_closes_the_picker():
    state = drive([["openRepoPicker"], ["setRepo", "acme/api", "main"]], maxRepos=1)

    assert state["popover"] is None
    assert state["repos"] == [{"slug": "acme/api", "ref": "main"}]
    assert state["changes"] == [{"repos": [{"repo_id": "acme/api", "ref": "main"}]}]


def test_replacing_an_entry_is_allowed_at_the_limit_and_closes_the_picker():
    state = drive(
        [["openRepoPicker", 0], ["observe", "canSelectRepo", "acme/web", "main"], ["setRepo", "acme/web", "main"]],
        maxRepos=1,
        initialRepos=[{"repo_id": "acme/api", "ref": "main"}],
    )

    assert state["observations"] == [True]
    assert state["repos"] == [{"slug": "acme/web", "ref": "main"}]
    assert state["popover"] is None


def test_selection_state_updates_when_a_chip_is_removed():
    state = drive(
        [
            ["observe", "isRepoSelected", "acme/api"],
            ["observe", "canSelectRepo", "acme/api", "main"],
            ["observe", "selectionNote", "acme/api", "main", "default"],
            ["remove", 0],
            ["observe", "isRepoSelected", "acme/api"],
            ["observe", "canSelectRepo", "acme/api", "main"],
        ],
        initialRepos=[{"repo_id": "acme/api", "ref": "main"}],
    )

    assert state["observations"] == [True, False, "", False, True]


def test_a_repository_can_be_added_on_another_branch_and_shows_all_selected_branches():
    state = drive(
        [
            ["openRepoPicker"],
            ["observe", "canSelectRepo", "acme/api", "main"],
            ["setRepo", "acme/api", "main"],
            ["observe", "selectionNote", "acme/api", "main", "default"],
        ],
        initialRepos=[{"repo_id": "acme/api", "ref": "feature"}],
    )

    assert state["observations"] == [True, "feature, main"]
    assert state["repos"] == [{"slug": "acme/api", "ref": "feature"}, {"slug": "acme/api", "ref": "main"}]


def test_an_unspecified_branch_uses_the_translated_default_label():
    state = drive(
        [["observe", "selectionNote", "acme/api", "main", "predefinida"]],
        initialRepos=[{"repo_id": "acme/api", "ref": ""}, {"repo_id": "acme/api", "ref": "feature"}],
    )

    assert state["observations"] == ["predefinida, feature"]


def test_an_unspecified_branch_prevents_adding_the_same_default_branch_again():
    state = drive(
        [["openRepoPicker"], ["observe", "canSelectRepo", "acme/api", "main"], ["setRepo", "acme/api", "main"]],
        initialRepos=[{"repo_id": "acme/api", "ref": ""}],
    )

    assert state["observations"] == [False]
    assert state["repos"] == [{"slug": "acme/api", "ref": ""}]
    assert state["changes"] == []


def test_replacement_allows_the_current_entry_but_not_another_identical_entry():
    state = drive(
        [
            ["openRepoPicker", 0],
            ["observe", "canSelectRepo", "acme/api", "main"],
            ["observe", "canSelectRepo", "acme/web", "main"],
        ],
        initialRepos=[{"repo_id": "acme/api", "ref": "main"}, {"repo_id": "acme/web", "ref": "main"}],
    )

    assert state["observations"] == [True, False]


def test_branch_selection_keeps_repository_search_context_for_the_next_addition():
    state = drive([
        ["openRepoPicker"],
        ["search", "acme"],
        ["loaded"],
        ["setRepo", "acme/api", "main"],
        ["openBranchPicker", 0],
        ["setBranch", "feature"],
        ["openRepoPicker"],
    ])

    assert state["query"] == "acme"
    assert state["repos"] == [{"slug": "acme/api", "ref": "feature"}]
    assert [request["picker"] for request in state["requests"]] == ["repo", "branch"]


def test_unique_repos_refuse_the_same_repository_on_another_branch():
    state = drive(
        [["openRepoPicker"], ["observe", "canSelectRepo", "g/app", "develop"], ["setRepo", "g/app", "develop"]],
        uniqueRepos=True,
        maxRepos=5,
        initialRepos=[{"repo_id": "g/app", "ref": "main"}],
    )

    assert state["observations"] == [False]
    assert state["repos"] == [{"slug": "g/app", "ref": "main"}]
    assert state["conflictIndex"] == 0
    assert state["changes"] == []


def test_unique_repos_still_allow_changing_the_branch_of_the_same_entry():
    state = drive(
        [["openBranchPicker", 0], ["setBranch", "develop"]],
        uniqueRepos=True,
        maxRepos=5,
        initialRepos=[{"repo_id": "g/app", "ref": "main"}],
    )

    assert state["repos"] == [{"slug": "g/app", "ref": "develop"}]
    assert state["conflictIndex"] is None


def test_without_unique_repos_another_branch_is_still_allowed():
    state = drive([["setRepo", "g/app", "develop"]], maxRepos=5, initialRepos=[{"repo_id": "g/app", "ref": "main"}])

    assert state["repos"] == [{"slug": "g/app", "ref": "main"}, {"slug": "g/app", "ref": "develop"}]
    assert state["conflictIndex"] is None


def _three_repos():
    return [{"repo_id": slug, "ref": "main"} for slug in ("g/a", "g/b", "g/c")]


def test_make_main_moves_the_row_first_and_publishes_it():
    state = drive([["makeMain", 2]], initialRepos=_three_repos())

    assert [r["slug"] for r in state["repos"]] == ["g/c", "g/a", "g/b"]
    assert state["changes"][-1]["repos"][0]["repo_id"] == "g/c"


def test_make_main_follows_the_flagged_conflict_row():
    state = drive([["_flagConflict", 1], ["makeMain", 2]], initialRepos=_three_repos())

    assert state["conflictIndex"] == 2


def test_make_main_follows_the_row_being_edited():
    state = drive([["openBranchPicker", 2], ["makeMain", 2]], initialRepos=_three_repos())

    assert state["editingIndex"] == 0
    assert state["repos"][0]["slug"] == "g/c"


def test_make_main_ignores_the_main_row():
    state = drive([["makeMain", 0]], initialRepos=_three_repos())

    assert [r["slug"] for r in state["repos"]] == ["g/a", "g/b", "g/c"]
    assert state["changes"] == []


def test_removing_the_main_row_promotes_the_next_one():
    state = drive([["remove", 0]], initialRepos=[{"repo_id": "g/a", "ref": "main"}, {"repo_id": "g/b", "ref": "main"}])

    assert state["changes"][-1]["repos"][0]["repo_id"] == "g/b"


@pytest.mark.parametrize("ref", ["main", "feature"])
def test_clicking_a_selected_row_unselects_it(ref):
    state = drive(
        [["openRepoPicker"], ["toggleRepo", "acme/api", "main"]],
        uniqueRepos=True,
        initialRepos=[{"repo_id": "acme/api", "ref": ref}],
    )

    assert state["repos"] == []
    assert state["changes"] == [{"repos": []}]
    assert state["popover"] == "repo"


def test_toggle_adds_the_default_branch_beside_another_branch():
    state = drive(
        [["openRepoPicker"], ["toggleRepo", "acme/api", "main"], ["toggleRepo", "acme/api", "main"]],
        initialRepos=[{"repo_id": "acme/api", "ref": "feature"}],
    )

    assert state["changes"] == [
        {"repos": [{"repo_id": "acme/api", "ref": "feature"}, {"repo_id": "acme/api", "ref": "main"}]},
        {"repos": [{"repo_id": "acme/api", "ref": "feature"}]},
    ]


def test_selection_note_is_empty_on_the_default_branch_and_lists_others():
    state = drive(
        [
            ["observe", "selectionNote", "acme/api", "main", "default"],
            ["observe", "selectionNote", "acme/web", "main", "default"],
        ],
        initialRepos=[{"repo_id": "acme/api", "ref": "main"}, {"repo_id": "acme/web", "ref": "feature"}],
    )

    assert state["observations"] == ["", "feature"]


def test_selected_rows_stay_clickable_at_the_limit():
    state = drive(
        [
            ["openRepoPicker"],
            ["observe", "canToggleRepo", "acme/api", "main"],
            ["observe", "canToggleRepo", "acme/new", "main"],
        ],
        maxRepos=2,
        initialRepos=[{"repo_id": "acme/api", "ref": "main"}, {"repo_id": "acme/web", "ref": "main"}],
    )

    assert state["observations"] == [True, False]


@pytest.mark.parametrize(
    ("overrides", "data", "expected"),
    [
        pytest.param(
            {}, _select_all(3, ["p/1", "p/2", "p/3"]), {"label": "Select all 3 matching", "disabled": False}, id="fits"
        ),
        pytest.param(
            {"maxRepos": 5},
            _select_all(14, [f"p/{i:02d}" for i in range(1, 15)]),
            {"label": "Select first 5 of 14", "disabled": False},
            id="first-n",
        ),
        pytest.param(
            {"initialRepos": [{"repo_id": "p/1", "ref": "main"}, {"repo_id": "p/2", "ref": "main"}]},
            _select_all(2, [], ["p/1", "p/2"]),
            {"label": "All 2 selected", "disabled": True},
            id="all-selected",
        ),
        pytest.param(
            {"maxRepos": 2, "initialRepos": [{"repo_id": "x/1", "ref": "main"}, {"repo_id": "x/2", "ref": "main"}]},
            _select_all(3, ["p/1", "p/2", "p/3"]),
            {"label": "Limit reached", "disabled": True},
            id="limit-reached",
        ),
    ],
)
def test_select_all_label_states(overrides, data, expected):
    state = drive([["applySelectAll", data]], **overrides)

    assert state["selectAllRow"] == expected


def test_select_all_adds_candidates_with_one_change_event_and_reports_leftovers():
    slugs = [f"p/{i:02d}" for i in range(1, 15)]
    state = drive([["openRepoPicker"], ["applySelectAll", _select_all(14, slugs)], ["selectAllMatching"]], maxRepos=5)

    assert state["repos"] == [{"slug": slug, "ref": "main"} for slug in slugs[:5]]
    assert len(state["changes"]) == 1
    assert state["selectAllNote"] == "9 matching didn't fit"
    assert state["selectAllRow"] == {"label": "Limit reached", "disabled": True}


def test_select_all_under_a_raised_limit_adds_up_to_it():
    slugs = [f"p/{i:02d}" for i in range(1, 71)]
    state = drive([["openRepoPicker"], ["applySelectAll", _select_all(70, slugs)], ["selectAllMatching"]], maxRepos=50)

    assert state["repos"] == [{"slug": slug, "ref": "main"} for slug in slugs[:50]]
    assert state["selectAllNote"] == "20 matching didn't fit"


def test_unselecting_a_matching_repo_reopens_select_all():
    slugs = [f"p/{i:02d}" for i in range(1, 15)]
    state = drive(
        [
            ["openRepoPicker"],
            ["applySelectAll", _select_all(14, slugs)],
            ["selectAllMatching"],
            ["toggleRepo", "p/01", "main"],
        ],
        maxRepos=5,
    )

    assert state["selectAllRow"] == {"label": "Select first 1 of 10", "disabled": False}
    assert state["selectAllNote"] == ""


def test_select_all_row_is_hidden_without_data_or_for_a_single_choice():
    assert drive([])["selectAllRow"] is None
    assert drive([["applySelectAll", _select_all(3, ["p/1"])]], maxRepos=1)["selectAllRow"] is None


def test_picking_a_filter_refreshes_list_and_facets():
    state = drive([["toggleFilterMenu", "language"], ["pickFilter", "language", "Python"]])

    assert state["language"] == "Python"
    assert state["filterMenu"] is None
    assert state["requests"][-1]["picker"] == "repo"
    assert state["requests"][-1]["event"] == "refresh"
    assert state["filterRequests"] == ["refresh"]


def test_a_new_list_request_hides_old_rows_and_drops_select_all():
    state = drive([
        ["openRepoPicker"],
        ["loaded"],
        ["applySelectAll", _select_all(3, ["p/1"])],
        ["event", "htmx:beforeRequest", "repoSearch"],
    ])

    assert (state["repoLoading"], state["selectAllData"]) == (True, None)


def test_opening_loads_the_filters_once():
    state = drive([["openRepoPicker"], ["closePopover"], ["openRepoPicker"]])

    assert state["filterRequests"] == ["refresh"]


def test_filter_find_matches_case_insensitively():
    state = drive([
        ["set", "filterFind", "DJ"],
        ["observe", "matchesFilterFind", "django"],
        ["observe", "matchesFilterFind", "api"],
    ])

    assert state["observations"] == [True, False]


def test_opening_a_filter_menu_clears_its_find_box():
    state = drive([
        ["set", "filterFind", "py"],
        ["toggleFilterMenu", "language"],
        ["observe", "matchesFilterFind", "Go"],
    ])

    assert state["observations"] == [True]


@pytest.mark.parametrize("event", ["htmx:sendError", "htmx:responseError"])
def test_a_failed_search_drops_the_previous_select_all(event):
    state = drive([
        ["applySelectAll", _select_all(3, ["p/1"])],
        ["event", "htmx:beforeRequest", "repoSearch"],
        ["event", event, "repoSearch"],
    ])

    assert state["selectAllRow"] is None


def test_select_all_re_adds_a_matching_repo_unselected_after_the_list_loaded():
    state = drive(
        [
            ["openRepoPicker"],
            ["applySelectAll", _select_all(3, ["a/1", "a/2", "x/1"], ["x/1"])],
            ["toggleRepo", "x/1", "main"],
            ["selectAllMatching"],
        ],
        initialRepos=[{"repo_id": "x/1", "ref": "main"}],
    )

    assert sorted(repo["slug"] for repo in state["repos"]) == ["a/1", "a/2", "x/1"]
    assert state["selectAllNote"] == ""


def test_escape_closes_an_open_filter_menu_before_the_picker():
    state = drive([["openRepoPicker"], ["toggleFilterMenu", "language"], ["escapeRepoPopover"]])
    assert (state["filterMenu"], state["popover"]) == (None, "repo")

    assert drive([["openRepoPicker"], ["escapeRepoPopover"]])["popover"] is None


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        pytest.param({}, [False, True], id="multi-branch"),
        pytest.param({"uniqueRepos": True}, [True, True], id="unique"),
    ],
)
def test_pressed_state_follows_what_a_click_would_do(overrides, expected):
    state = drive(
        [
            ["openRepoPicker"],
            ["observe", "isRepoPressed", "acme/api", "main"],
            ["observe", "isRepoPressed", "acme/web", "main"],
        ],
        initialRepos=[{"repo_id": "acme/api", "ref": "feature"}, {"repo_id": "acme/web", "ref": ""}],
        **overrides,
    )

    assert state["observations"] == expected


@pytest.mark.parametrize(("opener", "search"), [("openBranchPicker", "branchSearch"), ("openRepoPicker", "repoSearch")])
def test_a_picker_focuses_its_search_in_the_frame_that_shows_it(opener, search):
    """x-show reveals the popover on the next animation frame; focusing any earlier hits a hidden input."""
    repos = [{"repo_id": "acme/api", "ref": "main"}]

    assert drive([[opener, 0]], initialRepos=repos)["focused"] == []
    assert drive([[opener, 0], ["frame"]], initialRepos=repos)["focused"] == [search]


def test_the_branch_picker_opens_under_the_button_that_opened_it():
    button = {"rect": {"bottom": 140, "right": 670}}

    state = drive([["openBranchPicker", 0, button]], initialRepos=[{"repo_id": "acme/api", "ref": "main"}])

    assert state["branchAnchor"] == {"top": 40, "right": 30}


def test_the_branch_picker_opened_without_a_button_keeps_its_own_place():
    button = {"rect": {"bottom": 140, "right": 670}}

    state = drive(
        [["openBranchPicker", 0, button], ["closePopover"], ["openBranchPicker", 0]],
        initialRepos=[{"repo_id": "acme/api", "ref": "main"}],
    )

    assert state["branchAnchor"] is None


def test_who_opened_the_picker_hears_once_that_it_closed():
    state = drive([["openFor", "line"], ["closePopover"], ["closePopover"], ["openRepoPicker"], ["closePopover"]])

    assert state["observations"] == ["line closed"]


def test_picking_the_only_repository_closes_the_picker_for_who_opened_it():
    state = drive([["openFor", "line"], ["setRepo", "acme/api", "main"]], maxRepos=1)

    assert state["observations"] == ["line closed"]


def test_moving_on_to_the_branch_picker_drops_who_opened_the_repository_picker():
    state = drive([["setRepo", "acme/api", "main"], ["openFor", "line"], ["openBranchPicker", 0], ["closePopover"]])

    assert state["observations"] == []
