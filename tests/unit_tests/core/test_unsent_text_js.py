"""Behavioral tests for ``core/js/unsent-text.js``, driven under node against a stand-in ``localStorage``."""

from __future__ import annotations

import pytest

from tests.unit_tests.jsdriver import BROWSER_STORAGE, requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

UNSENT_TEXT_JS = DAIV_DIR / "core" / "static" / "core" / "js" / "unsent-text.js"

HARNESS = (
    BROWSER_STORAGE
    + """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const payload = JSON.parse(readFileSync(0, "utf8"));
const storage = browserStorage(payload.stored, { blocked: payload.blocked });
const listeners = {};
const sandbox = {
  window: {},
  document: { addEventListener: (name, cb) => { listeners[name] = cb; } },
};
Object.defineProperty(sandbox.window, "localStorage", {
  get: () => { if (payload.blocked) throw new Error("storage blocked"); return storage; },
});
vm.createContext(sandbox);
vm.runInContext(readFileSync(payload.src, "utf8"), sandbox);
const { UnsentText } = sandbox.window;
const open = (userId, page) => new UnsentText(userId, page);
const submit = (dataset) => listeners.submit({ target: { dataset } });
const kept = () => Object.fromEntries(Object.entries(storage).filter(([key]) => key.startsWith("daiv.unsent.")));
const answer = await (async () => { __SCENARIO__ })();
process.stdout.write(JSON.stringify(answer));
"""
)


def _run(scenario: str, *, stored: dict | None = None, blocked: bool = False):
    return run_node(
        HARNESS.replace("__SCENARIO__", scenario),
        {"src": str(UNSENT_TEXT_JS), "stored": stored or {}, "blocked": blocked},
    )


def test_each_person_and_page_has_its_own_text():
    out = _run("""
open(7, "new").keep("first");
open(7, "t1").keep("second");
return [open(7, "new").text, open(7, "t1").text, open(7, "t2").text, open(8, "new").text, open(70, "new").text];
""")

    assert out == ["first", "second", "", "", ""]


def test_emptying_the_text_deletes_its_entry():
    assert _run('const box = open(7, "new"); box.keep("x"); box.keep(""); return kept();') == {}


def test_opening_a_page_again_leaves_what_another_tab_typed_since():
    out = _run("""
const first = open(7, "new");
first.keep("one");
const second = open(7, "new");
second.keep("two");
open(7, "new").keep("two");
return open(7, "new").text;
""")

    assert out == "two"


@pytest.mark.parametrize(("typed_elsewhere", "left"), [("", ""), ("later", "later")])
def test_settling_a_sent_message_spares_what_another_tab_typed_since(typed_elsewhere, left):
    out = _run(f"""
const sender = open(7, "t1");
sender.keep("sent");
if ({typed_elsewhere!r}) open(7, "t1").keep({typed_elsewhere!r});
sender.settle("");
return open(7, "t1").text;
""")

    assert out == left


def test_moving_the_text_leaves_nothing_on_the_first_page():
    out = _run("""
const first = open(7, "new");
first.keep("typed");
first.moveTo("t1");
return [open(7, "new").text, open(7, "t1").text];
""")

    assert out == ["", "typed"]


def test_signing_out_deletes_only_that_persons_texts():
    others = {"daiv.unsent.70.new": "theirs", "daiv.sidebar.width": "320", "daiv:last-login-method": "passkey"}

    out = _run(
        'submit({ signsOut: "7" }); return { ...storage };',
        stored={"daiv.unsent.7.new": "a", "daiv.unsent.7.t1": "b", **others},
    )

    assert out.pop("daiv.unsent-signed-out.7")
    assert out == others


def test_another_forms_submit_deletes_nothing():
    stored = {"daiv.unsent.7.new": "a"}

    assert _run("submit({}); return { ...storage };", stored=stored) == stored


def test_a_page_left_open_across_a_sign_out_keeps_nothing_even_after_signing_in_again():
    out = _run("""
const left = open(7, "t1");
left.keep("before");
submit({ signsOut: "7" });
left.keep("after");
const signedInAgain = open(7, "t1");
const shown = signedInAgain.text;
left.keep("later");
left.moveTo("t2");
const fromLeft = kept();
signedInAgain.keep("mine");
return { shown, fromLeft, now: kept() };
""")

    assert out == {"shown": "", "fromLeft": {}, "now": {"daiv.unsent.7.t1": "mine"}}


def test_blocked_storage_raises_nothing():
    out = _run(
        """
const box = open(7, "new");
box.keep("x");
box.settle("");
box.keep("y");
box.moveTo("t1");
submit({ signsOut: "7" });
return box.text;
""",
        blocked=True,
    )

    assert out == "y"
