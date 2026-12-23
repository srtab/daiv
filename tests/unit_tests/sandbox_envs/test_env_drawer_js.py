"""``env-drawer.js``, the environment drawer's unsaved-changes guard, driven under node."""

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

ENV_DRAWER_JS = DAIV_DIR / "sandbox_envs" / "static" / "sandbox_envs" / "js" / "env-drawer.js"

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { source, steps } = JSON.parse(readFileSync(0, "utf8"));
const components = {};
const listeners = {};
const out = {};

const fields = [
  { name: "csrfmiddlewaretoken", value: "t1" },
  { name: "name", value: "dev" },
  { name: "env-paste-mode", value: "merge", overlay: true },
  { name: "", value: "", typed: true },
  { name: "", value: "", typed: true, overlay: true },
];
const field = (name) => ({
  token: fields[0], name: fields[1], pasteMode: fields[2], draft: fields[3], pasteText: fields[4],
}[name]);
for (const f of fields) {
  f.matches = () => !!f.typed;
  f.closest = () => (f.overlay ? {} : null);
}
const form = {
  elements: fields,
  querySelector: () => null,
  requestSubmit: () => { out.resubmitted = true; },
};
const opener = { isConnected: true, focus: () => { out.focusReturned = true; } };
let modal = false;
const panel = { contains: () => true };
const document = {
  activeElement: opener,
  addEventListener: (name, cb) => cb(),
  querySelector: () => (modal ? {} : null),
};
let nested = false;
const sandbox = {
  document,
  Alpine: { data: (name, factory) => (components[name] = factory) },
  FormData: class { constructor(f) { return f.elements.filter((e) => e.name).map((e) => [e.name, e.value]); } },
  htmx: { ajax: () => { out.loads = (out.loads ?? 0) + 1; return Promise.resolve(); } },
  addEventListener: (name, cb) => { listeners[name] = cb; },
  removeEventListener: () => {},
  drawerFocus: { whenShown: () => {}, topLayer: (p) => (nested ? {} : p) },
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(readFileSync(source, "utf8"), sandbox);

const drawer = components.envDrawer();
drawer.$el = { addEventListener: () => {} };
drawer.$nextTick = (cb) => cb();
drawer.$refs = {
  panel,
  body: { querySelector: () => form, replaceChildren: () => {} },
  skeleton: { content: { cloneNode: () => ({}) } },
  discardDialog: { showModal: () => { out.asked = true; modal = true; }, close: () => { modal = false; } },
};
drawer.init();
drawer.openDrawer({ mode: "edit", url: "/edit/" });
const settle = (verb) => drawer.onSettle({ detail: { requestConfig: { verb } } });

const act = {
  load: () => settle("get"),
  rejected: () => settle("post"),
  type: ([name, value]) => { field(name).value = value; },
  close: () => drawer.requestClose(),
  escape: () => drawer.onEscape({ preventDefault: () => { out.prevented = true; } }),
  discard: () => drawer.discard(),
  saved: () => listeners["env-updated"](),
  nested: () => { nested = true; },
  retry: () => drawer.retry(),
  unload: () => listeners.beforeunload({ preventDefault: () => { out.unloadWarned = true; } }),
};
for (const [name, arg] of steps) act[name](arg);
process.stdout.write(JSON.stringify({ ...out, open: drawer.open }));
"""


def _drive(*steps):
    return run_node(
        HARNESS, {"source": str(ENV_DRAWER_JS), "steps": [s if isinstance(s, tuple) else (s,) for s in steps]}
    )


@pytest.mark.parametrize("how", ["close", "escape"])
def test_an_unchanged_form_closes_at_once_and_gives_focus_back(how):
    result = _drive("load", how)

    assert result["open"] is False
    assert "asked" not in result
    assert result["focusReturned"] is True


@pytest.mark.parametrize("how", ["close", "escape"])
@pytest.mark.parametrize("field", ["name", "draft"])
def test_a_changed_form_asks_and_stays_open(how, field):
    result = _drive("load", ("type", (field, "acme/api")), how)

    assert result["open"] is True
    assert result["asked"] is True


def test_escape_that_opens_the_question_does_not_reach_the_dialog():
    assert _drive("load", ("type", ("name", "x")), "escape")["prevented"] is True


def test_a_change_put_back_is_no_change():
    result = _drive("load", ("type", ("name", "x")), ("type", ("name", "dev")), "close")

    assert result["open"] is False
    assert "asked" not in result


def test_the_paste_overlay_and_the_csrf_token_are_not_changes():
    steps = [("type", ("token", "t2")), ("type", ("pasteMode", "replace")), ("type", ("pasteText", "A=1"))]

    assert "asked" not in _drive("load", *steps, "close")


def test_a_form_sent_back_with_errors_still_counts_as_changed():
    assert _drive("load", ("type", ("name", "taken")), "rejected", "close")["asked"] is True


def test_escape_leaves_the_drawer_to_the_overlay_nested_in_it():
    result = _drive("load", ("type", ("name", "x")), "nested", "escape")

    assert result["open"] is True
    assert "asked" not in result


def test_escape_on_the_question_does_not_ask_again():
    assert "prevented" not in _drive("load", ("type", ("name", "x")), "close", "escape")


def test_discarding_and_saving_close_without_asking():
    changed = ("load", ("type", ("name", "x")))

    assert _drive(*changed, "close", "discard")["open"] is False
    assert _drive(*changed, "saved") == {"loads": 1, "focusReturned": True, "open": False}


def test_leaving_the_page_warns_only_with_unsaved_changes():
    assert _drive("load", ("type", ("name", "x")), "unload")["unloadWarned"] is True
    assert "unloadWarned" not in _drive("load", "unload")
    assert "unloadWarned" not in _drive("load", ("type", ("name", "x")), "close", "discard", "unload")


def test_retrying_a_failed_save_sends_the_form_again():
    result = _drive("load", ("type", ("name", "x")), "retry")

    assert result["resubmitted"] is True
    assert result["loads"] == 1
