"""Drive ``service-account-page.js``'s Alpine state under node: the inline name field and Deactivate / Activate."""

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

const { src, saveError, keyPlaceholder, steps, name = "RT" } = JSON.parse(readFileSync(0, "utf8"));
const fetches = [];
const dispatched = [];
const pending = [];
const toasts = [];
const focused = [];
const prevented = [];
const placeholders = [];
const sandbox = {
  document: { title: `${name} — DAIV` },
  window: { showToast: (message, level) => toasts.push([message, level]) },
  fetch: (url, options) => {
    fetches.push({ url, method: options.method, body: JSON.parse(options.body), csrf: options.headers["X-CSRFToken"] });
    return new Promise((resolve, reject) => pending.push({ resolve, reject }));
  },
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(src, "utf8"), sandbox);

const page = sandbox.window.serviceAccountPage({
  url: "/api/users/service-accounts/7", csrfToken: "tok", name, active: true, labels: { saveError, keyPlaceholder },
});
Object.assign(page, {
  $nextTick: (cb) => cb(),
  $refs: { name: { focus: () => focused.push("name") } },
  $dispatch: (event, detail) => dispatched.push([event, detail]),
});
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
  else if (action === "respond") {
    const [status, body] = value;
    pending.shift().resolve({ ok: status < 400, status, json: async () => body });
  } else if (action === "offline") pending.shift().reject(new TypeError("Failed to fetch"));
  await flush();
  const { draft, saved, active, saving, nameError } = page;
  seen.push({ draft, saved, active, saving, nameError });
  placeholders.push(page.keyPlaceholder);
}
const { title } = sandbox.document;
process.stdout.write(JSON.stringify({ fetches, toasts, focused, prevented, dispatched, seen, placeholders, title }));
"""


def _run(*steps, name="RT"):
    payload = {
        "src": str(SERVICE_ACCOUNT_PAGE_JS),
        "saveError": SAVE_ERROR,
        "keyPlaceholder": KEY_PLACEHOLDER,
        "steps": list(steps),
        "name": name,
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
