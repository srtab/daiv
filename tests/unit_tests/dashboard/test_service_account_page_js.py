"""Drive ``service-account-page.js``'s Alpine state under node: the inline name field, Deactivate / Activate and the
Repositories list."""

from __future__ import annotations

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

SERVICE_ACCOUNT_PAGE_JS = DAIV_DIR / "dashboard/static/dashboard/js/service-account-page.js"
SAVE_ERROR = "Couldn't save. Check your connection and try again."
KEY_PLACEHOLDER = "Key name (e.g. %(name)s production)"

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { src, saveError, keyPlaceholder, steps, name = "RT", repositories = [] } = JSON.parse(readFileSync(0, "utf8"));
const fetches = [];
const dispatched = [];
const pending = [];
const toasts = [];
const focused = [];
const prevented = [];
const placeholders = [];
const dialog = [];
const repos = [];
const triggered = [];
const listeners = {};
const joined = [];
const errors = [];
const sandbox = {
  document: { title: `${name} — DAIV` },
  requestAnimationFrame: (cb) => cb(),
  window: {
    showToast: (message, level) => toasts.push([message, level]),
    htmx: { trigger: (element, event) => triggered.push(event) },
    surfaceGroup: {
      join: (close) => {
        joined.push(close);
        return () => triggered.push("announce");
      },
    },
    pickerError: { showIn: (list) => errors.push(list.id), row: () => ({}) },
  },
  fetch: (url, options) => {
    const body = options.body === undefined ? null : JSON.parse(options.body);
    fetches.push({ url, method: options.method, body, csrf: options.headers["X-CSRFToken"] });
    return new Promise((resolve, reject) => pending.push({ resolve, reject }));
  },
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(src, "utf8"), sandbox);

const page = sandbox.window.serviceAccountPage({
  url: "/api/users/service-accounts/7",
  csrfToken: "tok",
  name,
  active: true,
  repositories,
  repositoryAddUrl: "/api/users/service-accounts/7/repositories",
  repositoryRemoveUrl: "/api/users/service-accounts/7/repositories",
  labels: { saveError, keyPlaceholder, removeRepository: "Remove %(slug)s" },
});
Object.assign(page, {
  $nextTick: (cb) => cb(),
  $refs: {
    name: { focus: () => focused.push("name") },
    addRepository: { focus: () => focused.push("addRepository") },
    addFirstRepository: { focus: () => focused.push("addFirstRepository") },
    removeDialog: { showModal: () => dialog.push("open"), close: () => dialog.push("close") },
    repoSearch: { focus: () => focused.push("repoSearch") },
    repoPickerList: { id: "repo-picker-list" },
    repositories: { getBoundingClientRect: () => ({ top: 100, right: 800 }) },
  },
  $el: { addEventListener: (event, cb) => { listeners[event] = cb; } },
  $dispatch: (event, detail) => dispatched.push([event, detail]),
});
page.init();
const flush = () => new Promise((resolve) => setImmediate(resolve));
const keydown = (fields) => page.onNameKeydown({ ...fields, preventDefault: () => prevented.push(fields.key) });
const seen = [];
for (const [action, value] of steps) {
  if (action === "type") page.draft = value;
  else if (action === "enter") keydown({ key: "Enter" });
  else if (action === "escape") keydown({ key: "Escape" });
  else if (action === "key") keydown(value);
  else if (action === "blur") page.saveName({ fromEnter: false });
  else if (action === "active") page.setActive(value);
  else if (action === "pick") page.toggleRepo(value, "main");
  else if (action === "askRemove") page.confirmRemove(value);
  else if (action === "remove") page.removeRepository();
  else if (action === "open") page.openRepoPicker({ getBoundingClientRect: () => ({ bottom: 140, right: 780 }) });
  else if (action === "escapePicker") page.escapeRepoPicker();
  else if (action === "otherSurfaceOpens") joined.forEach((close) => close());
  else if (action === "htmx") listeners[value[0]]({ target: page.$refs[value[1]] });
  else if (action === "respond") {
    const [status, body] = value;
    pending.shift().resolve({ ok: status < 400, status, json: async () => body });
  } else if (action === "offline") pending.shift().reject(new TypeError("Failed to fetch"));
  await flush();
  const { draft, saved, active, saving, nameError, repoSaving, removing } = page;
  seen.push({ draft, saved, active, saving, nameError });
  const listed = page.repositories.map(({ repo_id, reachable }) => [repo_id, reachable]);
  const { listedSlugs: slugs, pickerOpen: open, repoLoading: loading } = page;
  repos.push({ repoSaving, removing, listed, slugs, open, loading });
  placeholders.push(page.keyPlaceholder);
}
const { title } = sandbox.document;
const labels = repositories.map(({ repo_id }) => page.removeLabel(repo_id));
const pickable = ["isRepoSelected", "isRepoPressed", "canToggleRepo", "selectionNote"].map((name) => page[name]("x"));
const out = { fetches, toasts, focused, prevented, dispatched, seen, placeholders, title };
const picker = { open: page.pickerOpen, anchor: page.pickerAnchor, loading: page.repoLoading, triggered };
const wiring = { errors, joined: joined.length };
process.stdout.write(JSON.stringify({ ...out, ...wiring, dialog, repos, labels, pickable, picker }));
"""


def _run(*steps, name="RT", repositories=()):
    payload = {
        "src": str(SERVICE_ACCOUNT_PAGE_JS),
        "saveError": SAVE_ERROR,
        "keyPlaceholder": KEY_PLACEHOLDER,
        "steps": list(steps),
        "name": name,
        "repositories": [{"repo_id": slug, "reachable": reachable} for slug, reachable in repositories],
    }
    return run_node(HARNESS, payload)


def test_enter_saves_the_stripped_name_and_keeps_focus():
    result = _run(("type", " RT 2 "), ("enter", None), ("respond", [200, {"name": "RT 2", "is_active": True}]))

    assert result["fetches"] == [
        {"url": "/api/users/service-accounts/7", "method": "PATCH", "body": {"name": "RT 2"}, "csrf": "tok"}
    ]
    assert result["seen"][1]["saving"] == "name"
    assert result["seen"][-1] == {"draft": "RT 2", "saved": "RT 2", "active": True, "saving": None, "nameError": ""}
    assert result["focused"] == ["name"]
    assert result["title"] == "RT 2 — DAIV"
    assert result["dispatched"] == [["service-account-renamed", {"name": "RT 2"}]]
    assert result["toasts"] == []


def test_enter_and_escape_keep_their_default_off_the_field():
    result = _run(("type", "Jira"), ("escape", None), ("type", "RT 2"), ("enter", None))

    assert result["prevented"] == ["Escape", "Enter"]
    assert [fetch["body"] for fetch in result["fetches"]] == [{"name": "RT 2"}]


def test_keys_that_end_an_ime_composition_neither_save_nor_revert():
    result = _run(
        ("type", "東京"),
        ("key", {"key": "Enter", "isComposing": True}),
        ("key", {"key": "Enter", "keyCode": 229}),
        ("key", {"key": "Escape", "isComposing": True}),
    )

    assert result["fetches"] == []
    assert result["prevented"] == []
    assert result["seen"][-1]["draft"] == "東京"


def test_the_key_placeholder_names_the_account_as_written_and_follows_a_rename():
    result = _run(
        ("type", "Jira"), ("enter", None), ("respond", [200, {"name": "Jira", "is_active": True}]), name="Pay$&Co"
    )

    assert result["placeholders"][0] == "Key name (e.g. Pay$&Co production)"
    assert result["placeholders"][-1] == "Key name (e.g. Jira production)"


def test_the_tab_title_takes_the_new_name_as_written():
    result = _run(("type", "Pay$&Co"), ("enter", None), ("respond", [200, {"name": "Pay$&Co", "is_active": True}]))

    assert result["title"] == "Pay$&Co — DAIV"


def test_the_tab_title_replaces_a_name_that_holds_the_separator():
    renamed = _run(
        ("type", "Jira"), ("enter", None), ("respond", [200, {"name": "Jira", "is_active": True}]), name="RT — EU"
    )

    assert renamed["title"] == "Jira — DAIV"


def test_a_cleared_or_unchanged_name_sends_nothing_and_shows_the_saved_one():
    result = _run(("type", ""), ("enter", None), ("type", "   "), ("blur", None), ("type", "RT"), ("blur", None))

    assert result["fetches"] == []
    assert [state["draft"] for state in result["seen"]] == ["", "RT", "   ", "RT", "RT", "RT"]


def test_escape_puts_the_saved_name_back():
    result = _run(("type", "Jira"), ("escape", None))

    assert result["fetches"] == []
    assert result["seen"][-1]["draft"] == "RT"


def test_a_refused_name_on_enter_stays_in_the_field_with_the_message():
    result = _run(
        ("type", "Jira sync"),
        ("enter", None),
        ("respond", [422, {"detail": "Another service account is named Jira sync."}]),
    )

    assert result["seen"][-1] == {
        "draft": "Jira sync",
        "saved": "RT",
        "active": True,
        "saving": None,
        "nameError": "Another service account is named Jira sync.",
    }
    assert result["focused"] == ["name"]
    assert result["toasts"] == []


def test_a_refused_name_on_blur_shows_the_saved_name_with_the_message():
    result = _run(
        ("type", "Jira sync"),
        ("blur", None),
        ("respond", [422, {"detail": "Another service account is named Jira sync."}]),
    )

    assert result["seen"][-1]["draft"] == "RT"
    assert result["seen"][-1]["nameError"] == "Another service account is named Jira sync."
    assert result["focused"] == []


def test_enter_then_blur_while_saving_sends_once():
    result = _run(
        ("type", "RT 2"), ("enter", None), ("blur", None), ("respond", [200, {"name": "RT 2", "is_active": True}])
    )

    assert len(result["fetches"]) == 1


def test_a_failed_name_save_shows_the_toast_and_the_saved_name():
    for failure in (("respond", [500, {}]), ("offline", None)):
        result = _run(("type", "RT 2"), ("enter", None), failure)

        assert result["toasts"] == [[SAVE_ERROR, "error"]]
        assert result["seen"][-1] == {"draft": "RT", "saved": "RT", "active": True, "saving": None, "nameError": ""}


def test_deactivate_and_activate_save_the_active_state():
    result = _run(
        ("active", False),
        ("respond", [200, {"name": "RT", "is_active": False}]),
        ("active", True),
        ("respond", [200, {"name": "RT", "is_active": True}]),
    )

    assert [fetch["body"] for fetch in result["fetches"]] == [{"is_active": False}, {"is_active": True}]
    assert [(state["active"], state["saving"]) for state in result["seen"]] == [
        (True, "active"),
        (False, None),
        (False, "active"),
        (True, None),
    ]


def test_a_failed_deactivate_shows_the_toast_and_stays_active():
    result = _run(("active", False), ("offline", None))

    assert result["toasts"] == [[SAVE_ERROR, "error"]]
    assert result["seen"][-1]["active"] is True


REPOSITORIES_URL = "/api/users/service-accounts/7/repositories"


def _listed(result):
    return [state["listed"] for state in result["repos"]]


def test_picking_a_repository_shows_its_row_disabled_then_takes_the_saved_row():
    result = _run(
        ("pick", "acme/web-shop"),
        ("respond", [201, {"repo_id": "acme/web-shop", "reachable": True}]),
        repositories=[("acme/infra", False)],
    )

    assert result["fetches"] == [
        {"url": REPOSITORIES_URL, "method": "POST", "body": {"repo_id": "acme/web-shop"}, "csrf": "tok"}
    ]
    assert result["repos"][0]["repoSaving"] is True
    assert _listed(result) == [
        [["acme/infra", False], ["acme/web-shop", True]],
        [["acme/infra", False], ["acme/web-shop", True]],
    ]
    assert result["repos"][-1]["repoSaving"] is False
    assert result["toasts"] == []


def test_a_refused_repository_is_taken_off_with_the_servers_message():
    detail = "DAIV can't reach acme/x, so RT can't list it."

    result = _run(("pick", "acme/x"), ("respond", [422, {"detail": detail}]))

    assert _listed(result) == [[["acme/x", True]], []]
    assert result["toasts"] == [[detail, "error"]]


def test_a_failed_add_restores_the_saved_list_and_says_so():
    failed = _run(("pick", "acme/x"), ("respond", [500, {}]), repositories=[("acme/infra", True)])
    offline = _run(("pick", "acme/x"), ("offline", None))

    assert failed["repos"][-1]["listed"] == [["acme/infra", True]]
    assert failed["toasts"] == offline["toasts"] == [[SAVE_ERROR, "error"]]
    assert offline["repos"][-1]["listed"] == []


def test_a_listed_repository_or_a_second_pick_while_saving_sends_nothing():
    result = _run(("pick", "acme/infra"), ("pick", "acme/a"), ("pick", "acme/b"), repositories=[("acme/infra", True)])

    assert [fetch["body"] for fetch in result["fetches"]] == [{"repo_id": "acme/a"}]
    assert result["pickable"] == [False, False, False, ""]


def test_removing_asks_first_then_deletes_and_focuses_the_add_button():
    result = _run(
        ("askRemove", "acme/web-shop"),
        ("remove", None),
        ("respond", [204, None]),
        repositories=[("acme/web-shop", True), ("acme/infra", True)],
    )

    assert result["dialog"] == ["open", "close"]
    assert result["repos"][0]["removing"] == "acme/web-shop"
    assert result["fetches"] == [
        {"url": f"{REPOSITORIES_URL}?repo_id=acme%2Fweb-shop", "method": "DELETE", "body": None, "csrf": "tok"}
    ]
    assert result["repos"][1]["repoSaving"] is True
    assert result["repos"][-1]["listed"] == [["acme/infra", True]]
    assert result["focused"] == ["addRepository"]
    assert result["labels"] == ["Remove acme/web-shop", "Remove acme/infra"]


def test_removing_the_last_repository_focuses_the_empty_states_button():
    result = _run(
        ("askRemove", "acme/web-shop"),
        ("remove", None),
        ("respond", [204, None]),
        repositories=[("acme/web-shop", True)],
    )

    assert result["repos"][-1]["listed"] == []
    assert result["focused"] == ["addFirstRepository"]


def test_a_failed_remove_keeps_the_row_and_says_so():
    result = _run(
        ("askRemove", "acme/web-shop"), ("remove", None), ("offline", None), repositories=[("acme/web-shop", True)]
    )

    assert result["repos"][-1]["listed"] == [["acme/web-shop", True]]
    assert result["toasts"] == [[SAVE_ERROR, "error"]]
    assert result["focused"] == ["addRepository"]


def test_the_picker_opens_under_its_button_and_fetches_a_fresh_list():
    result = _run(("open", None))

    assert result["picker"] == {
        "open": True,
        "anchor": {"top": 40, "right": 20},
        "loading": True,
        "triggered": ["announce", "refresh"],
    }
    assert result["focused"] == ["repoSearch"]


def test_the_picker_stays_shut_while_a_repository_saves():
    result = _run(("pick", "acme/a"), ("open", None))

    assert result["picker"] == {"open": False, "anchor": None, "loading": False, "triggered": []}


def test_an_add_hands_focus_back_to_the_add_button_left_showing():
    added = _run(("pick", "acme/web-shop"), ("respond", [201, {"repo_id": "acme/web-shop", "reachable": True}]))
    refused = _run(("pick", "acme/x"), ("respond", [422, {"detail": "DAIV can't reach acme/x, so RT can't list it."}]))

    assert added["focused"] == ["addRepository"]
    assert refused["focused"] == ["addFirstRepository"]


def test_escape_closes_an_open_picker_and_focuses_add_but_a_closed_or_displaced_one_takes_no_focus():
    escaped = _run(("open", None), ("escapePicker", None), repositories=[("acme/infra", True)])
    already_closed = _run(("escapePicker", None))
    displaced = _run(("open", None), ("otherSurfaceOpens", None))

    assert (escaped["repos"][-1]["open"], escaped["focused"]) == (False, ["repoSearch", "addRepository"])
    assert already_closed["focused"] == []
    assert (displaced["repos"][-1]["open"], displaced["focused"]) == (False, ["repoSearch"])


def test_init_joins_the_surface_group_and_tracks_the_picker_list_requests():
    loaded = _run(("open", None), ("htmx", ["htmx:afterSwap", "repoPickerList"]))
    failed = _run(("open", None), ("htmx", ["htmx:responseError", "repoSearch"]))
    searching = _run(("htmx", ["htmx:beforeRequest", "repoSearch"]))

    assert loaded["joined"] == 1
    assert loaded["picker"]["triggered"] == ["announce", "refresh"]
    assert [state["loading"] for state in loaded["repos"]] == [True, False]
    assert (failed["repos"][-1]["loading"], failed["errors"]) == (False, ["repo-picker-list"])
    assert searching["repos"][-1]["loading"] is True


def test_the_pickers_exclude_follows_the_saved_list():
    result = _run(
        ("pick", "acme/web-shop"),
        ("respond", [201, {"repo_id": "acme/web-shop", "reachable": True}]),
        ("askRemove", "acme/infra"),
        ("remove", None),
        ("respond", [204, None]),
        repositories=[("acme/infra", True)],
    )

    assert result["repos"][1]["slugs"] == "acme/infra,acme/web-shop"
    assert result["repos"][-1]["slugs"] == "acme/web-shop"
