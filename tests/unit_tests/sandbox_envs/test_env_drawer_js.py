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
const out = {};

const fields = {
  token: { name: "csrfmiddlewaretoken", value: "t1" },
  name: { name: "name", value: "dev" },
  draft: { name: "", value: "", typed: true },
};
for (const f of Object.values(fields)) f.matches = () => !!f.typed;
const control = { querySelector: () => null, focus: () => { out.focused = "described control"; } };
let errors = [];
const form = {
  elements: Object.values(fields),
  querySelector: (selector) => (selector === '[aria-describedby~="cpu_error"]' ? control : null),
  querySelectorAll: () => errors,
  requestSubmit: () => { out.resubmitted = true; },
};
const opener = { isConnected: true, focus: () => { out.focusReturned = true; } };
let modal = false;
const panel = { contains: () => true, focus: () => {} };
const scroller = { scrollTop: 400 };
const document = {
  activeElement: opener,
  addEventListener: (name, cb) => cb(),
  querySelector: () => (modal ? {} : null),
};
let nested = false;
let pending = null;
const sandbox = {
  document,
  Alpine: { data: (name, factory) => (components[name] = factory) },
  FormData: class { constructor(f) { return f.elements.filter((e) => e.name).map((e) => [e.name, e.value]); } },
  htmx: {
    ajax: (verb, url) => { pending = url; out.loads = (out.loads ?? 0) + 1; return Promise.resolve(); },
    // As htmx does, the aborted request ends unsuccessfully before `trigger` returns.
    trigger: (el, name) => {
      if (name !== "htmx:abort" || !pending) return;
      (out.aborted ??= []).push(pending);
      pending = null;
      drawer.onAfterRequest({ detail: { successful: false } });
    },
  },
  drawerFocus: {
    whenShown: (el) => { out.shownFocus = el.name; }, topLayer: () => (nested ? {} : panel),
    shown: (el) => el.getClientRects().length > 0,
  },
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(readFileSync(source, "utf8"), sandbox);

const drawer = components.envDrawer();
drawer.$root = {};
const ticks = [];
drawer.$nextTick = (cb) => ticks.push(cb);
drawer.$refs = {
  panel,
  retry: { name: "retry" },
  body: { querySelector: () => form, replaceChildren: () => { out.cleared = drawer.url; }, parentElement: scroller },
  skeleton: { content: { cloneNode: () => ({}) } },
  discardDialog: { showModal: () => { out.asked = true; modal = true; }, close: () => { modal = false; } },
};
drawer.openDrawer({ mode: "edit", url: "/edit/" });
const request = (verb) => ({ detail: { requestConfig: { verb } } });
const settle = (verb) => drawer.onSettle(request(verb));

const hiddenError = { getClientRects: () => [], scrollIntoView: () => { out.revealed = "hidden"; } };
const cpuError = { id: "cpu_error", getClientRects: () => [{}], scrollIntoView: () => { out.revealed = "cpu"; } };

const act = {
  load: () => { pending = null; drawer.onAfterRequest({ detail: { successful: true } }); settle("get"); },
  open: (url) => drawer.openDrawer({ mode: "edit", url }),
  backdrop: (clicks) => drawer.onBackdropClick({ detail: clicks }),
  loadFailed: () => { pending = null; drawer.onAfterRequest({ detail: { successful: false } }); },
  save: () => drawer.onBeforeRequest(request("post")),
  saveFailed: () => drawer.onAfterRequest({ detail: { successful: false } }),
  saveRejected: () => {
    errors = [hiddenError, cpuError];
    drawer.onAfterRequest({ detail: { successful: true } });
    settle("post");
  },
  rejected: () => settle("post"),
  type: ([name, value]) => { fields[name].value = value; },
  close: () => drawer.requestClose(),
  escape: () => drawer.onEscape({ preventDefault: () => { out.prevented = true; } }),
  discard: () => drawer.discard(),
  saved: () => drawer.close(),
  nested: () => { nested = true; },
  retry: () => drawer.retry(),
  unload: () => drawer.onUnload({ preventDefault: () => { out.unloadWarned = true; } }),
};
for (const [name, arg] of steps) act[name](arg);
const { open, error, saving } = drawer;
process.stdout.write(JSON.stringify({ ...out, open, error, saving, scrollTop: scroller.scrollTop }));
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


def test_a_new_csrf_token_is_no_change():
    assert "asked" not in _drive("load", ("type", ("token", "t2")), "close")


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
    saved = _drive(*changed, "saved")
    assert saved["open"] is False
    assert "asked" not in saved


def test_leaving_the_page_warns_only_with_unsaved_changes():
    assert _drive("load", ("type", ("name", "x")), "unload")["unloadWarned"] is True
    assert "unloadWarned" not in _drive("load", "unload")
    assert "unloadWarned" not in _drive("load", ("type", ("name", "x")), "close", "discard", "unload")


def test_retrying_a_failed_save_sends_the_form_again():
    result = _drive("load", ("type", ("name", "x")), "retry")

    assert result["resubmitted"] is True
    assert result["loads"] == 1


@pytest.mark.parametrize("how", ["close", "escape", ("backdrop", 1)])
def test_a_running_save_keeps_the_drawer_open(how):
    result = _drive("load", ("type", ("name", "x")), "save", how)

    assert result["saving"] is True
    assert result["open"] is True
    assert "asked" not in result


def test_a_failed_save_can_be_sent_again_or_closed():
    result = _drive("load", ("type", ("name", "x")), "save", "saveFailed")

    assert result["error"] is True
    assert (result["shownFocus"], result["scrollTop"]) == ("retry", 0)
    assert _drive("load", ("type", ("name", "x")), "save", "saveFailed", "close")["asked"] is True


def test_a_rejected_save_reveals_its_first_visible_error_and_focuses_the_control_it_describes():
    result = _drive("load", "save", "saveRejected")

    assert result["revealed"] == "cpu"
    assert result["focused"] == "described control"
    assert result["saving"] is False


@pytest.mark.parametrize("reopened", ["/edit/", "/other/"])
def test_reopening_while_a_form_still_loads_aborts_that_load(reopened):
    result = _drive("close", ("open", reopened))

    assert result["aborted"] == ["/edit/"]
    assert result["cleared"] == reopened
    assert result["error"] is False


def test_the_backdrop_closes_only_a_loaded_drawer_and_not_on_a_double_click():
    assert _drive(("backdrop", 1))["open"] is True
    assert _drive("load", ("backdrop", 2))["open"] is True
    assert _drive("load", ("backdrop", 1))["open"] is False
    assert _drive("loadFailed", ("backdrop", 1))["open"] is False
