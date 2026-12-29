"""``plugin-parts.js``, following a skill's row and coming back to it, driven under node."""

from __future__ import annotations

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

SOURCE = str(DAIV_DIR / "plugins/static/plugins/js/plugin-parts.js")
BACK = "/dashboard/plugins/1/?parts=skill&at=cut"

HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { source, at, state, click, persisted } = JSON.parse(readFileSync(0, "utf8"));
const components = {}, shown = [], loads = [];
const location = { pathname: "/dashboard/plugins/1/", search: "?parts=skill", replace: (url) => loads.push(url) };
const window = Object.assign(new EventTarget(), {
  location,
  history: { state: null, replaceState: (_, title, url) => (location.search = url.slice(url.indexOf("?"))) },
});
const makeLink = (name) => ({
  dataset: { back: "/dashboard/plugins/1/?parts=skill&at=" + name },
  focus: () => shown.push(name), scrollIntoView: () => shown.push(name),
});
vm.runInNewContext(readFileSync(source, "utf8"), {
  window, document: { addEventListener: (type, start) => start() },
  Alpine: { data: (name, make) => (components[name] = make) },
});
const parts = Object.assign(components.pluginParts(), state, {
  $refs: at ? { at: makeLink(at) } : {}, $nextTick: (run) => run(),
});
parts.init();
if (click) parts.follow({ button: 0, ...click, currentTarget: makeLink("cut") });
if (persisted !== undefined) window.dispatchEvent(Object.assign(new Event("pageshow"), { persisted }));
process.stdout.write(JSON.stringify({ shown, loads, address: location.pathname + location.search }));
"""


def _drive(*, at: str = "", state: dict | None = None, click: dict | None = None, **steps) -> dict:
    return run_node(HARNESS, {"source": SOURCE, "at": at, "state": state or {}, "click": click} | steps)


def test_the_row_the_address_names_is_shown_and_focused():
    assert _drive(at="cut")["shown"] == ["cut", "cut"]
    assert _drive()["shown"] == []


def test_following_a_row_names_it_in_the_entry_it_leaves():
    assert _drive(click={})["address"] == BACK


@pytest.mark.parametrize("click", [{"button": 1}, {"ctrlKey": True}, {"metaKey": True}, {"shiftKey": True}])
def test_opening_it_elsewhere_leaves_the_address(click):
    assert _drive(click=click)["address"] == "/dashboard/plugins/1/?parts=skill"


def test_coming_back_to_a_kept_page_loads_it_again():
    assert _drive(click={}, persisted=True)["loads"] == [BACK]
    assert _drive(click={}, persisted=False)["loads"] == []
    assert _drive(persisted=True)["loads"] == []


@pytest.mark.parametrize("state", [{"dirty": True}, {"heldEdited": True}])
def test_a_kept_page_with_unsaved_edits_only_shows_the_row(state):
    result = _drive(click={}, persisted=True, state=state)

    assert (result["loads"], result["shown"]) == ([], ["cut", "cut"])
