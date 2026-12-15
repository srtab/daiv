"""Drive ``service-account-page.js``'s Alpine state under node: the inline name field, Deactivate / Activate, the
Repositories list and each repository's subscribers, and the Model section."""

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

const { src, saveError, keyPlaceholder, steps, name = "RT", repositories = [], model = {} } = JSON.parse(
  readFileSync(0, "utf8"),
);
const fetches = [];
const dispatched = [];
const pending = [];
const toasts = [];
const focused = [];
const prevented = [];
const placeholders = [];
const dialog = [];
const repos = [];
const subs = [];
const triggered = [];
const listeners = {};
const joined = [];
const errors = [];
const pickerSets = [];
const models = [];
const pickerRoot = {};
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
    Alpine: {
      $data: (element) => ({
        setSelection: (spec, level) => pickerSets.push([element === pickerRoot, spec, level]),
      }),
    },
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
  subscriberAddUrl: "/api/users/service-accounts/7/subscribers",
  subscriberRemoveUrl: "/api/users/service-accounts/7/subscribers",
  modelUrl: "/api/configuration/service-accounts/7/model",
  ...model,
  labels: {
    saveError,
    keyPlaceholder,
    removeRepository: "Remove %(slug)s",
    addSubscriber: "Add subscriber to %(slug)s",
    removeSubscriber: "Remove %(name)s from %(slug)s's subscribers",
    removalNote: "Removing it also unsubscribes %(names)s.",
  },
});
const subscriberButton = { getBoundingClientRect: () => ({ bottom: 160, right: 760 }) };
const addButtons = repositories.map(({ repo_id }) => ({
  dataset: { addSubscriber: repo_id },
  focus: () => focused.push(`addSubscriber:${repo_id}`),
}));
Object.assign(page, {
  $nextTick: (cb) => cb(),
  $refs: {
    name: { focus: () => focused.push("name") },
    addRepository: { focus: () => focused.push("addRepository") },
    addFirstRepository: { focus: () => focused.push("addFirstRepository") },
    removeDialog: { showModal: () => dialog.push("open"), close: () => dialog.push("close") },
    repoSearch: { focus: () => focused.push("repoSearch") },
    repoPickerList: { id: "repo-picker-list" },
    modelPicker: { firstElementChild: pickerRoot },
    subscriberSearch: { value: "stale", focus: () => focused.push("subscriberSearch") },
    subscriberPickerList: { id: "subscriber-picker-list", replaceChildren: () => triggered.push("cleared") },
    repositories: {
      getBoundingClientRect: () => ({ top: 100, right: 800 }),
      querySelectorAll: (selector) => (selector === "[data-add-subscriber]" ? addButtons : []),
    },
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
  else if (action === "openSubscribers") page.openSubscriberPicker(value, subscriberButton);
  else if (action === "subscribe") page.addSubscriber(value);
  else if (action === "unsubscribe") page.removeSubscriber(...value);
  else if (action === "htmx") listeners[value[0]]({ target: page.$refs[value[1]] });
  else if (action === "closed") page.saveModel(value);
  else if (action === "useDefault") page.useDefaultModel();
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
  const names = (repo) => [repo.repo_id, repo.subscribers.map((person) => person.name)];
  const chips = Object.fromEntries(page.repositories.map(names));
  const tagged = (repo) => [repo.repo_id, repo.subscribers.map(({ tag, warn }) => [tag, warn])];
  const tags = Object.fromEntries(page.repositories.map(tagged));
  const { rowSaving, subscriberPickerOpen: pickerOpen, subscriberRepo: repo, subscriberExclude: exclude } = page;
  subs.push({ chips, tags, rowSaving, pickerOpen, repo, exclude, loading: page.subscriberLoading });
  placeholders.push(page.keyPlaceholder);
  const { savedModel, savedThinkingLevel, modelError, cantRun, status, modelSet } = page;
  models.push({ savedModel, savedThinkingLevel, modelError, cantRun, status, modelSet, saving });
}
const { title } = sandbox.document;
const labels = repositories.map(({ repo_id }) => page.removeLabel(repo_id));
const pickable = ["isRepoSelected", "isRepoPressed", "canToggleRepo", "selectionNote"].map((name) => page[name]("x"));
const out = { fetches, toasts, focused, prevented, dispatched, seen, placeholders, title };
const picker = { open: page.pickerOpen, anchor: page.pickerAnchor, loading: page.repoLoading, triggered };
const wiring = { errors, joined: joined.length };
const subscribers = {
  subs,
  anchor: page.subscriberAnchor,
  removalNote: page.removalNote,
  notes: page.repositories.map((repo) => page.rowNote(repo)),
  locked: page.repositories.map((repo) => page.subscriberLocked(repo.repo_id)),
  chipLabel: page.removeSubscriberLabel("Bruno Reis", "acme/web-shop"),
  addLabel: page.addSubscriberLabel("acme/web-shop"),
  saved: page._savedRepositories.map((repo) => [repo.repo_id, repo.subscribers.map((p) => p.name)]),
};
const modelSection = { models, pickerSets };
process.stdout.write(
  JSON.stringify({ ...out, ...wiring, dialog, repos, labels, pickable, picker, ...subscribers, ...modelSection }),
);
"""


def _repository(slug, reachable, subscribers=None):
    repository = {"repo_id": slug, "reachable": reachable}
    if subscribers is not None:
        repository["subscribers"] = subscribers
    return repository


def _run(*steps, name="RT", repositories=(), model=None):
    payload = {
        "src": str(SERVICE_ACCOUNT_PAGE_JS),
        "saveError": SAVE_ERROR,
        "keyPlaceholder": KEY_PLACEHOLDER,
        "steps": list(steps),
        "name": name,
        "repositories": [_repository(*repository) for repository in repositories],
        "model": model or {},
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


SUBSCRIBERS_URL = "/api/users/service-accounts/7/subscribers"


def _chip(pk, name, *, tag="", warn=False):
    return {"id": pk, "name": name, "initials": name[:2].upper(), "color_index": 1, "tag": tag, "warn": warn}


CARLA = _chip(3, "Carla Mendes")
BRUNO = _chip(4, "Bruno Reis")


def test_the_subscriber_picker_opens_for_one_row_with_an_empty_search_and_shuts_the_repo_picker():
    result = _run(("open", None), ("openSubscribers", "acme/web-shop"), repositories=[("acme/web-shop", True, [CARLA])])

    assert result["subs"][-1] == {
        "chips": {"acme/web-shop": ["Carla Mendes"]},
        "tags": {"acme/web-shop": [["", False]]},
        "rowSaving": "",
        "pickerOpen": True,
        "repo": "acme/web-shop",
        "exclude": "3",
        "loading": False,
    }
    assert result["repos"][-1]["open"] is False
    assert result["anchor"] == {"top": 60, "right": 40}
    assert result["picker"]["triggered"] == ["announce", "refresh", "announce", "cleared"]
    assert result["focused"] == ["repoSearch", "subscriberSearch"]


def test_another_surface_or_the_repo_picker_shuts_the_subscriber_picker():
    displaced = _run(
        ("openSubscribers", "acme/web-shop"), ("otherSurfaceOpens", None), repositories=[("acme/web-shop", True)]
    )
    replaced = _run(("openSubscribers", "acme/web-shop"), ("open", None), repositories=[("acme/web-shop", True)])

    assert displaced["joined"] == 1
    assert displaced["subs"][-1]["pickerOpen"] is False
    assert (replaced["subs"][-1]["pickerOpen"], replaced["repos"][-1]["open"]) == (False, True)


def test_adding_a_subscriber_shows_the_chip_locks_its_row_then_takes_the_servers_chip():
    server_chip = {**BRUNO, "tag": "read-only"}

    result = _run(
        ("openSubscribers", "acme/web-shop"),
        ("subscribe", BRUNO),
        ("respond", [201, server_chip]),
        repositories=[("acme/web-shop", True, [CARLA]), ("acme/infra", True, [])],
    )

    assert result["fetches"] == [
        {"url": SUBSCRIBERS_URL, "method": "POST", "body": {"repo_id": "acme/web-shop", "user_id": 4}, "csrf": "tok"}
    ]
    assert result["subs"][1]["pickerOpen"] is False
    assert result["subs"][1]["rowSaving"] == "acme/web-shop"
    assert result["subs"][1]["chips"]["acme/web-shop"] == ["Carla Mendes", "Bruno Reis"]
    assert result["subs"][1]["tags"]["acme/web-shop"] == [["", False], ["", False]]
    assert result["subs"][-1]["rowSaving"] == ""
    assert result["subs"][-1]["tags"]["acme/web-shop"] == [["", False], ["read-only", False]]
    assert result["saved"] == [["acme/web-shop", ["Carla Mendes", "Bruno Reis"]], ["acme/infra", []]]
    assert result["focused"][-1] == "addSubscriber:acme/web-shop"
    assert result["toasts"] == []


def test_a_subscriber_save_locks_every_rows_buttons_and_takes_no_second_subscriber_change():
    result = _run(
        ("openSubscribers", "acme/web-shop"),
        ("subscribe", BRUNO),
        ("unsubscribe", ["acme/web-shop", 3]),
        ("unsubscribe", ["acme/infra", 3]),
        ("openSubscribers", "acme/infra"),
        repositories=[("acme/web-shop", True, [CARLA]), ("acme/infra", True, [CARLA])],
    )

    assert len(result["fetches"]) == 1
    assert result["locked"] == [True, True]
    assert result["subs"][-1]["pickerOpen"] is False


def test_a_refused_subscriber_is_taken_off_with_the_servers_message():
    detail = "Brenda Lopes can't read acme/web-shop, so Brenda Lopes can't subscribe to it."

    result = _run(
        ("openSubscribers", "acme/web-shop"),
        ("subscribe", _chip(5, "Brenda Lopes")),
        ("respond", [422, {"detail": detail}]),
        repositories=[("acme/web-shop", True, [CARLA])],
    )

    assert result["subs"][-1]["chips"] == {"acme/web-shop": ["Carla Mendes"]}
    assert result["toasts"] == [[detail, "error"]]


def test_a_failed_subscriber_save_restores_the_rows_saved_chips_and_says_so():
    for failure in (("respond", [500, {}]), ("offline", None)):
        added = _run(
            ("openSubscribers", "acme/web-shop"),
            ("subscribe", BRUNO),
            failure,
            repositories=[("acme/web-shop", True, [CARLA])],
        )
        removed = _run(("unsubscribe", ["acme/web-shop", 3]), failure, repositories=[("acme/web-shop", True, [CARLA])])

        for result in (added, removed):
            assert result["subs"][-1]["chips"] == {"acme/web-shop": ["Carla Mendes"]}
            assert result["subs"][-1]["rowSaving"] == ""
            assert result["toasts"] == [[SAVE_ERROR, "error"]]


def test_removing_a_subscriber_asks_nothing_deletes_and_focuses_the_rows_add_button():
    result = _run(
        ("unsubscribe", ["acme/web-shop", 3]),
        ("respond", [204, None]),
        repositories=[("acme/infra", True, []), ("acme/web-shop", True, [CARLA, BRUNO])],
    )

    assert result["dialog"] == []
    assert result["fetches"] == [
        {"url": f"{SUBSCRIBERS_URL}?repo_id=acme%2Fweb-shop&user_id=3", "method": "DELETE", "body": None, "csrf": "tok"}
    ]
    assert result["subs"][0]["rowSaving"] == "acme/web-shop"
    assert result["subs"][-1]["chips"] == {"acme/infra": [], "acme/web-shop": ["Bruno Reis"]}
    assert result["focused"] == ["addSubscriber:acme/web-shop"]


def test_the_subscriber_picker_list_requests_are_tracked_and_a_failed_search_says_so():
    loaded = _run(
        ("openSubscribers", "acme/web-shop"),
        ("htmx", ["htmx:beforeRequest", "subscriberSearch"]),
        ("htmx", ["htmx:afterSwap", "subscriberPickerList"]),
        repositories=[("acme/web-shop", True)],
    )
    failed = _run(
        ("openSubscribers", "acme/web-shop"),
        ("htmx", ["htmx:beforeRequest", "subscriberSearch"]),
        ("htmx", ["htmx:responseError", "subscriberSearch"]),
        repositories=[("acme/web-shop", True)],
    )

    assert [state["loading"] for state in loaded["subs"]] == [False, True, False]
    assert (failed["subs"][-1]["loading"], failed["errors"]) == (False, ["subscriber-picker-list"])


def test_each_rows_note_says_when_every_admin_hears():
    result = _run(
        repositories=[
            ("acme/infra", True, []),
            ("acme/billing-api", True, [_chip(6, "Dinis Sá", tag="can't read now", warn=True)]),
            ("acme/web-shop", True, [CARLA, _chip(7, "Eva Rocha", tag="inactive", warn=True)]),
            ("acme/legacy", True),
        ]
    )

    assert result["notes"] == ["none", "ineligible", "", "none"]


def test_the_labels_name_the_person_and_the_repository_as_written():
    result = _run()

    assert result["chipLabel"] == "Remove Bruno Reis from acme/web-shop's subscribers"
    assert result["addLabel"] == "Add subscriber to acme/web-shop"


def test_the_remove_dialog_names_the_rows_subscribers_and_none_when_it_has_none():
    named = _run(("askRemove", "acme/web-shop"), repositories=[("acme/web-shop", True, [CARLA, BRUNO])])
    empty = _run(("askRemove", "acme/infra"), repositories=[("acme/infra", True, [])])

    assert named["removalNote"] == "Removing it also unsubscribes Carla Mendes and Bruno Reis."
    assert empty["removalNote"] == ""


MODEL_URL = "/api/configuration/service-accounts/7/model"
SONNET = "openrouter:anthropic/claude-sonnet-5.5"


def _model_saved(model, level, cant_run=False):
    return ("respond", [200, {"agent_model": model, "agent_thinking_level": level, "cant_run": cant_run}])


def test_closing_the_picker_on_a_change_saves_the_model_and_level_with_the_picker_locked():
    result = _run(("closed", {"model": SONNET, "thinking_level": "high"}), _model_saved(SONNET, "high"))

    assert result["fetches"] == [
        {
            "url": MODEL_URL,
            "method": "PATCH",
            "body": {"agent_model": SONNET, "agent_thinking_level": "high"},
            "csrf": "tok",
        }
    ]
    assert [state["saving"] for state in result["models"]] == ["model", None]
    assert result["models"][-1] == {
        "savedModel": SONNET,
        "savedThinkingLevel": "high",
        "modelError": "",
        "cantRun": False,
        "status": "active",
        "modelSet": True,
        "saving": None,
    }
    assert result["pickerSets"] == [[True, SONNET, "high"]]


def test_closing_the_picker_unchanged_sends_nothing():
    result = _run(
        ("closed", {"model": SONNET, "thinking_level": "high"}), model={"model": SONNET, "thinkingLevel": "high"}
    )

    assert result["fetches"] == []


def test_a_level_alone_is_saved_and_counts_as_set():
    result = _run(("closed", {"model": "", "thinking_level": "high"}), _model_saved("", "high"))

    assert result["fetches"][0]["body"] == {"agent_model": "", "agent_thinking_level": "high"}
    assert (result["models"][0]["modelSet"], result["models"][-1]["modelSet"]) == (False, True)


def test_use_the_default_clears_the_picker_and_both_values():
    result = _run(("useDefault", None), _model_saved("", ""), model={"model": SONNET, "thinkingLevel": "high"})

    assert result["fetches"][0]["body"] == {"agent_model": "", "agent_thinking_level": ""}
    assert result["pickerSets"] == [[True, "", ""], [True, "", ""]]
    assert (result["models"][-1]["savedModel"], result["models"][-1]["modelSet"]) == ("", False)


def test_a_refused_model_shows_the_message_and_puts_the_saved_values_back():
    message = "DAIV can't use off:model-x now. Pick another model."
    result = _run(
        ("closed", {"model": "off:model-x", "thinking_level": "low"}),
        ("respond", [422, {"detail": message}]),
        model={"model": SONNET, "thinkingLevel": "high"},
    )

    assert result["models"][-1]["modelError"] == message
    assert (result["models"][-1]["savedModel"], result["models"][-1]["savedThinkingLevel"]) == (SONNET, "high")
    assert result["pickerSets"] == [[True, SONNET, "high"]]
    assert result["toasts"] == []


def test_a_failed_model_save_shows_the_toast_and_puts_the_saved_values_back():
    for failure in (("respond", [500, {}]), ("offline", None)):
        result = _run(("closed", {"model": SONNET, "thinking_level": ""}), failure)

        assert result["toasts"] == [[SAVE_ERROR, "error"]]
        assert result["pickerSets"] == [[True, "", ""]]
        assert result["models"][-1]["saving"] is None
        assert result["models"][-1]["savedModel"] == ""


def test_a_pick_while_another_save_runs_sends_nothing_and_puts_the_saved_values_back():
    result = _run(("active", False), ("closed", {"model": SONNET, "thinking_level": ""}))

    assert [fetch["body"] for fetch in result["fetches"]] == [{"is_active": False}]
    assert result["pickerSets"] == [[True, "", ""]]


def test_a_saved_model_ends_the_cant_run_state():
    result = _run(
        ("closed", {"model": SONNET, "thinking_level": ""}),
        _model_saved(SONNET, ""),
        model={"model": "off:model-x", "cantRun": True},
    )

    assert [(state["cantRun"], state["status"]) for state in result["models"]] == [(True, "cantRun"), (False, "active")]


def test_inactive_outranks_cant_run():
    result = _run(("active", False), ("respond", [200, {"name": "RT", "is_active": False}]), model={"cantRun": True})

    assert result["models"][-1]["status"] == "inactive"
