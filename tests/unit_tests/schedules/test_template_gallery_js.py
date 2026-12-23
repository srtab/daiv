"""``template-gallery.js``, the template gallery's Alpine component, driven under node."""

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

SOURCE = DAIV_DIR / "schedules" / "static" / "schedules" / "js" / "template-gallery.js"

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const components = {};
const listeners = {};
const sandbox = {
  window: { __scheduleFormDirty: payload.dirty },
  document: {
    addEventListener: (name, fn) => { listeners[name] = fn; },
    getElementById: () => ({ textContent: "[]" }),
  },
  Alpine: { data: (name, factory) => { components[name] = factory; } },
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(payload.source, "utf8"), sandbox);
listeners["alpine:init"]();
const gallery = components.templateGallery();
const dialog = { open: false, showModal() { this.open = true; } };
gallery.$refs = { replaceDialog: dialog };
gallery.open = true;
let prevented = false;
const use = (keys = {}) => gallery.confirmApply({
  button: 0, currentTarget: { href: "/create/?template=7" }, preventDefault: () => { prevented = true; }, ...keys,
});
// __BODY__
"""


def _run(body: str, *, dirty: bool):
    return run_node(HARNESS.replace("// __BODY__", body), {"source": str(SOURCE), "dirty": dirty})


REPORT = "process.stdout.write(JSON.stringify([prevented, dialog.open, gallery.replacementUrl]));"


def test_a_template_opens_at_once_over_an_untouched_form():
    assert _run("use();" + REPORT, dirty=False) == [False, False, ""]


def test_a_template_asks_before_it_replaces_an_edited_form():
    assert _run("use();" + REPORT, dirty=True) == [True, True, "/create/?template=7"]


def test_a_template_opened_in_another_tab_asks_nothing():
    assert _run("use({ ctrlKey: true });" + REPORT, dirty=True) == [False, False, ""]


def test_escape_closes_the_dialog_before_the_gallery():
    body = """
use();
gallery.onEscape();
const behindDialog = gallery.open;
dialog.open = false;
gallery.onEscape();
process.stdout.write(JSON.stringify([behindDialog, gallery.open]));
"""
    assert _run(body, dirty=True) == [True, False]
