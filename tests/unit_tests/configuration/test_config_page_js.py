"""``config-page.js``, the configuration page's unsaved-changes guard, driven under node."""

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

CONFIG_PAGE_JS = DAIV_DIR / "configuration" / "static" / "configuration" / "js" / "config-page.js"

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const target = () => {
  const listeners = {};
  return {
    addEventListener: (type, fn) => { (listeners[type] ??= []).push(fn); },
    fire: (type, event = {}) => { for (const fn of listeners[type] ?? []) fn(event); },
  };
};
let fields = [["csrfmiddlewaretoken", "t"], ["rows-TOTAL_FORMS", "1"], ["name", "saved"]];
let factory;
const window = { ...target(), assigned: [], location: { assign: (url) => window.assigned.push(url) } };
const secret = { value: "" };
const document = { ...target(), getElementsByName: () => [secret] };
const sandbox = {
  window, document, setTimeout,
  FormData: class { constructor() { return fields; } },
  Alpine: { data: (name, fn) => { factory = fn; } },
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(payload.source, "utf8"), sandbox);
document.fire("alpine:init");
const page = factory(payload.config);
const link = (href, extra = {}) => ({
  href, protocol: new URL(href).protocol, target: "", hasAttribute: () => false, getAttribute: () => href, ...extra,
});
let submitted = 0;
let asked = 0;
const discardLink = link("https://daiv.test/config/agent/");
let watcher;
page.$watch = (key, fn) => { watcher = fn; };
page.$nextTick = (fn) => fn();
page.$refs = {
  form: { ...target(), submit: () => { submitted += 1; }, contains: (el) => Boolean(el?.inForm) },
  leaveDialog: { showModal: () => { asked += 1; } },
  discard: discardLink,
};
page.init();
document.fire("alpine:initialized");
const edit = async (next) => {
  fields = next;
  page.$refs.form.fire("input");
  await new Promise((resolve) => setTimeout(resolve));
  return page.dirty;
};
const event = (extra = {}) => ({
  defaultPrevented: false, button: 0, preventDefault() { this.defaultPrevented = true; }, ...extra,
});
const click = (to, extra = {}) => {
  const clicked = event({ target: { closest: () => to }, ...extra });
  document.fire("click", clicked);
  return clicked.defaultPrevented;
};
const unload = () => {
  const leaving = event();
  window.fire("beforeunload", leaving);
  return leaving.defaultPrevented;
};
const elsewhere = link("https://daiv.test/config/memory/");
const out = (value) => process.stdout.write(JSON.stringify(value));
// __BODY__
"""

EDITED = '[["csrfmiddlewaretoken", "t"], ["rows-TOTAL_FORMS", "1"], ["name", "edited"]]'


def _run(body: str, *, dirty: bool = False):
    payload = {"source": str(CONFIG_PAGE_JS), "config": {"dirty": dirty}}
    return run_node(HARNESS.replace("// __BODY__", body), payload)


def test_an_edit_counts_as_unsaved_until_it_is_undone():
    assert _run(f"const saved = fields; out([await edit({EDITED}), await edit(saved)]);") == [True, False]


def test_an_added_row_counts_as_unsaved_until_it_is_removed():
    body = """
const saved = fields;
const added = await edit([saved[0], ["rows-TOTAL_FORMS", "2"], saved[2], ["rows-1-name", ""]]);
out([added, await edit([saved[0], ["rows-TOTAL_FORMS", "2"], saved[2]])]);
"""
    assert _run(body) == [True, False]


def test_nothing_is_asked_without_unsaved_changes():
    assert _run("out([click(elsewhere), asked, unload()]);") == [False, 0, False]


def test_a_link_asks_and_leaving_goes_there_without_the_browser_prompt():
    body = f"""
await edit({EDITED});
const stopped = click(elsewhere);
page.leave();
out([stopped, asked, window.assigned, unload()]);
"""
    assert _run(body) == [True, 1, ["https://daiv.test/config/memory/"], False]


def test_a_re_rendered_rejected_save_is_unsaved_from_the_start():
    assert _run("out([page.dirty, click(elsewhere), unload()]);", dirty=True) == [True, True, True]


@pytest.mark.parametrize(
    "act",
    [
        "click(discardLink)",
        'window.fire("submit", event({ target: page.$refs.form }))',
        'page.clearSecret("clear_token")',
    ],
    ids=["discard", "save", "clear-secret"],
)
def test_discarding_or_saving_lets_one_unload_through(act):
    assert _run(f"{act}; out([asked, unload(), unload()]);", dirty=True) == [0, False, True]


@pytest.mark.parametrize(
    "submit",
    ["event({ target: page.$refs.form, defaultPrevented: true })", "event({ target: {} })"],
    ids=["dropped-repeat", "another-form"],
)
def test_a_submit_that_does_not_save_the_page_keeps_the_guard(submit):
    assert _run(f'window.fire("submit", {submit}); out(unload());', dirty=True) is True


@pytest.mark.parametrize(
    "act",
    [
        "click(elsewhere, { ctrlKey: true })",
        "click(elsewhere, { button: 1 })",
        "click(elsewhere, { defaultPrevented: true })",
        'click(link("https://daiv.test/x", { target: "_blank" }))',
        'click(link("https://daiv.test/x", { getAttribute: () => "#content" }))',
        'click(link("mailto:a@example.com"))',
        "click(null)",
    ],
)
def test_a_click_that_keeps_the_page_open_asks_nothing(act):
    assert _run(f"{act}; out(asked);", dirty=True) == 0


@pytest.mark.parametrize(
    ("in_form", "dirty", "scrolled"),
    [("true", "true", [{"block": "nearest"}]), ("false", "true", []), ("true", "false", [])],
    ids=["a-field", "elsewhere", "undone"],
)
def test_the_bar_does_not_rise_over_the_focused_field(in_form, dirty, scrolled):
    body = f"""
const calls = [];
document.activeElement = {{ inForm: {in_form}, scrollIntoView: (options) => calls.push(options) }};
watcher({dirty});
out(calls);
"""
    assert _run(body) == scrolled


def test_clearing_a_secret_submits_the_form_marked():
    assert _run('page.clearSecret("clear_token"); out([secret.value, submitted]);') == ["on", 1]
