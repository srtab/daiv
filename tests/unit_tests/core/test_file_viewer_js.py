"""``file-viewer.js``, the file tree and the open file beside it, driven under node."""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

SOURCES = [str(DAIV_DIR / "core/static/core/js/fetch-html.js"), str(DAIV_DIR / "core/static/core/js/file-viewer.js")]

# A pane is its path, the ids of its folded parts and whether it is the "couldn't open" one. `answers` holds what the
# server says for each path: a pane's parts, "unopened", "offline", "error" or "signed-out"; "slow" waits to "arrive".
HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { sources, answers, steps, address, firstFailed } = JSON.parse(readFileSync(0, "utf8"));
const requests = [], components = {}, arrivals = [], focused = [], scrolled = [];
const location = { href: `https://daiv.test/page${address}` };
Object.defineProperty(location, "hash", { get: () => new URL(location.href).hash });

const makePane = (path, parts = [], failed = false) => {
  const pane = {
    dataset: { path }, busy: false, top: 0, title: { textContent: path },
    parts: parts.map((id) => ({
      id, open: false, closest: () => pane.parts.find((part) => part.id === id),
      scrollIntoView: () => scrolled.push(id),
    })),
    openAll: { textContent: "Open all" },
    setAttribute: () => (pane.busy = true), removeAttribute: () => (pane.busy = false),
    querySelector: (what) =>
      what === "[role=status]" ? (failed ? {} : null) : what === "h3" ? pane.title : parts.length ? pane.openAll : null,
    querySelectorAll: () => pane.parts,
    getBoundingClientRect: () => ({ top: pane.top }),
    replaceWith: (next) => (shown = next),
    scrollIntoView: () => scrolled.push("pane"),
    focus: () => focused.push("pane"),
    cloneNode: () => makePane("", [], true),
  };
  return pane;
};
let shown = makePane("MAIN.md", firstFailed ? [] : ["file--one", "file--two"], firstFailed);
const folder = { open: false };
const buttons = Object.keys(answers).map((path) => {
  const attributes = path === "MAIN.md" ? { "aria-current": "true" } : {};
  return {
    tagName: "BUTTON", dataset: { file: path, url: path === "MAIN.md" ? "/page" : `/page?file=${path}` }, attributes,
    setAttribute: (name, value) => (attributes[name] = value), removeAttribute: (name) => delete attributes[name],
    closest: () => (path === "b.md" ? folder : null),
  };
});
const sandbox = {
  URL, Map, URLSearchParams, console,
  document: { addEventListener: (name, fn) => fn() },
  window: { location, history: { pushState: (state, title, url) => (location.href = String(url)) } },
  Alpine: { data: (name, make) => (components[name] = make) },
  DOMParser: class { parseFromString(pane) { return { getElementById: () => pane }; } },
  fetch: async (url, { headers }) => {
    const path = new URL(url, location.href).searchParams.get("file") ?? "MAIN.md";
    requests.push([url, headers["HX-Request"]]);
    let answer = answers[path];
    if (answer?.slow) { await new Promise((resolve) => arrivals.push(resolve)); answer = answer.slow; }
    if (answer === "offline") throw new TypeError("Failed to fetch");
    return {
      ok: answer !== "error", redirected: answer === "signed-out",
      text: async () =>
        answer === "signed-out" ? null : answer === "unopened" ? makePane(path, [], true) : makePane(path, answer),
    };
  },
};
vm.createContext(sandbox);
for (const source of sources) vm.runInContext(readFileSync(source, "utf8"), sandbox);

const viewer = components.fileViewer();
viewer.$root = {
  dataset: { main: "MAIN.md" }, querySelector: () => shown, querySelectorAll: () => buttons,
};
viewer.$refs = {
  picker: { focus: () => focused.push("picker") }, current: { textContent: "" },
  failed: { content: { firstElementChild: makePane("", [], true) } },
};
viewer.init();
const click = (target, keys = {}) => {
  let prevented = false;
  target.closest = () => target;
  viewer.onClick({ target, button: 0, ...keys, preventDefault: () => (prevented = true) });
  return prevented;
};
const states = [];
const act = {
  open: (path) => click(buttons.find((button) => button.dataset.file === path)),
  tab: (path) => click(buttons.find((button) => button.dataset.file === path), { ctrlKey: true }),
  link: (path, hash) =>
    click({ tagName: "A", dataset: { file: path }, href: `https://daiv.test/page?file=${path}${hash}` }),
  anchor: (hash) => click({ tagName: "A", dataset: {}, href: `${location.href.split("#")[0]}${hash}` }),
  goto: (url) => { location.href = `https://daiv.test${url}`; viewer.onPopState(); },
  all: () => click({ dataset: { openAll: "" } }),
  list: () => (viewer.listed = true),
  scroll: () => (shown.top = -50),
  mend: (path) => (answers[path] = []),
  arrive: () => arrivals.shift()(),
};
for (const [name, ...args] of steps) {
  const prevented = act[name](...args);
  await new Promise((resolve) => setTimeout(resolve));
  states.push({
    shown: shown.dataset.path || shown.title.textContent, failed: Boolean(shown.querySelector("[role=status]")),
    current: buttons.filter((button) => "aria-current" in button.attributes).map((button) => button.dataset.file),
    address: location.href.replace("https://daiv.test/page", ""), prevented: prevented === true, busy: shown.busy,
    open: shown.parts.filter((part) => part.open).map((part) => part.id), all: shown.openAll.textContent,
    listed: viewer.listed, folder: folder.open,
  });
}
process.stdout.write(JSON.stringify({ states, requests, focused, scrolled, first: shown.parts.map((p) => p.open) }));
"""


def drive(*steps: tuple[str, ...], address: str = "", first_failed: bool = False, **answers: Any) -> dict[str, Any]:
    files = {"MAIN.md": [], "a.md": [], "b.md": ["file--part"]} | {
        f"{name}.md": answer for name, answer in answers.items()
    }
    data = {"sources": SOURCES, "answers": files, "steps": list(steps), "address": address, "firstFailed": first_failed}
    return run_node(HARNESS, data)


def test_a_file_opens_in_place_and_the_address_follows():
    result = drive(("open", "a.md"))

    [state] = result["states"]
    assert (state["shown"], state["current"], state["address"]) == ("a.md", ["a.md"], "?file=a.md")
    assert (state["prevented"], state["busy"]) == (True, False)
    assert result["requests"] == [["/page?file=a.md", "true"]]


def test_back_shows_the_one_before_without_asking_again():
    result = drive(("open", "a.md"), ("goto", "/page"), ("goto", "/page?file=a.md"))

    assert [state["shown"] for state in result["states"]] == ["a.md", "MAIN.md", "a.md"]
    assert len(result["requests"]) == 1


@pytest.mark.parametrize("answer", ["unopened", "offline", "error", "signed-out"])
def test_one_that_can_t_be_fetched_says_so_and_is_asked_for_again_while_opened_ones_stay(answer):
    result = drive(("open", "a.md"), ("open", "MAIN.md"), ("mend", "a.md"), ("open", "a.md"), a=answer)

    failed, main, _, again = result["states"]
    assert (failed["shown"], failed["failed"], failed["current"]) == ("a.md", True, ["a.md"])
    assert (main["shown"], main["failed"]) == ("MAIN.md", False)
    assert (again["shown"], again["failed"]) == ("a.md", False)


@pytest.mark.parametrize("steps", [[("open", "MAIN.md")], [("open", "a.md"), ("open", "MAIN.md")]])
def test_a_first_file_that_could_not_be_opened_is_asked_for_when_picked_again(steps):
    result = drive(*steps, first_failed=True)

    state = result["states"][-1]
    assert (state["shown"], state["failed"]) == ("MAIN.md", False)
    assert result["requests"][-1] == ["/page", "true"]


def test_a_slow_answer_does_not_replace_the_file_opened_after_it():
    result = drive(("open", "a.md"), ("open", "b.md"), ("arrive",), a={"slow": []})

    assert [state["shown"] for state in result["states"]] == ["MAIN.md", "b.md", "b.md"]


def test_a_click_that_asks_for_a_new_tab_is_left_to_the_browser():
    result = drive(("tab", "a.md"))

    assert (result["states"][0]["prevented"], result["requests"]) == (False, [])


def test_a_link_opens_its_file_and_the_part_it_names():
    with_part = drive(("link", "b.md", "#file--part"))
    assert (with_part["states"][0]["shown"], with_part["states"][0]["open"]) == ("b.md", ["file--part"])
    assert with_part["scrolled"] == ["file--part"]

    assert drive(("link", "a.md", ""))["focused"] == ["pane"]


def test_a_heading_link_and_the_address_open_their_part():
    assert drive(("anchor", "#file--two"))["states"][0]["open"] == ["file--two"]
    assert drive(("list",), address="#file--one")["states"][0]["open"] == ["file--one"]


def test_all_parts_open_and_close_together():
    opened, closed = drive(("all",), ("all",))["states"]

    assert (opened["open"], opened["all"]) == (["file--one", "file--two"], "Close all")
    assert (closed["open"], closed["all"]) == ([], "Open all")


def test_picking_from_the_folded_tree_folds_it_and_keeps_the_focus():
    result = drive(("list",), ("open", "a.md"))

    assert [state["listed"] for state in result["states"]] == [True, False]
    assert result["focused"] == ["picker"]


def test_a_file_opened_from_far_down_the_page_starts_at_its_top():
    assert drive(("scroll",), ("open", "a.md"))["scrolled"] == ["pane"]


def test_a_link_into_a_folded_folder_unfolds_it():
    result = drive(("link", "a.md", ""), ("link", "b.md", ""))

    assert [state["folder"] for state in result["states"]] == [False, True]
