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
const storage = browserStorage(payload.stored, { blocked: payload.blocked, quota: payload.quota });
let now = 1_000_000;
// Loads a page that says `userId` is signed in, or nobody.
const loadPage = (userId) => {
  const listeners = {};
  const sandbox = {
    window: {},
    document: {
      addEventListener: (name, cb) => { listeners[name] = cb; },
      currentScript: { dataset: userId ? { userId } : {} },
    },
    Date: { now: () => now },
  };
  Object.defineProperty(sandbox.window, "localStorage", {
    get: () => { if (payload.blocked) throw new Error("storage blocked"); return storage; },
  });
  vm.createContext(sandbox);
  vm.runInContext(readFileSync(payload.src, "utf8"), sandbox);
  return {
    open: (userId, page) => new sandbox.window.UnsentText(userId, page),
    submit: (dataset) => listeners.submit({ target: { dataset } }),
  };
};
const { open, submit } = loadPage("7");
const send = (box, id, text) => { box.keep(text); box.send({ id, threadId: "t1", text }); };
const kept = () => Object.fromEntries(Object.entries(storage).filter(([key]) => key.startsWith("daiv.unsent.")));
const answer = await (async () => { __SCENARIO__ })();
process.stdout.write(JSON.stringify(answer));
"""
)


def _run(scenario: str, *, stored: dict | None = None, blocked: bool = False, quota: int | None = None):
    return run_node(
        HARNESS.replace("__SCENARIO__", scenario),
        {"src": str(UNSENT_TEXT_JS), "stored": stored or {}, "blocked": blocked, "quota": quota},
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
def test_sending_the_text_spares_what_another_tab_typed_since(typed_elsewhere, left):
    out = _run(f"""
const sender = open(7, "t1");
sender.keep("sent");
if ({typed_elsewhere!r}) open(7, "t1").keep({typed_elsewhere!r});
sender.send({{ id: "m1", threadId: "t1", text: "sent" }});
sender.accepted("m1");
return open(7, "t1").text;
""")

    assert out == left


def test_a_message_on_its_way_is_kept_beside_what_is_typed_next():
    out = _run("""
const box = open(7, "t1");
send(box, "m1", "a long message");
box.keep("x");
const reloaded = open(7, "t1").text;
box.accepted("m1");
return [box.text, reloaded, kept()];
""")

    assert out == ["x", "a long message\n\nx", {"daiv.unsent.7.t1": "x"}]


@pytest.mark.parametrize("failing", [["m1", "m2"], ["m2", "m1"]])
@pytest.mark.parametrize(("typed", "below"), [("", ""), ("typed since", "\n\ntyped since")])
@pytest.mark.parametrize("reload", [False, True])
def test_messages_come_back_in_the_order_they_were_sent(failing, typed, below, reload):
    out = _run(f"""
let box = open(7, "t1");
send(box, "m1", "do A");
now += 1;
send(box, "m2", "then do B");
box.keep({typed!r});
box.refused({failing[0]!r}, {{ unsure: false }});
if ({str(reload).lower()}) box = open(7, "t1");
else box.refused({failing[1]!r}, {{ unsure: false }});
return [box.text, open(7, "t1").text];
""")

    assert out == [f"do A\n\nthen do B{below}"] * 2


def test_a_message_coming_back_goes_above_a_returned_one_the_person_rewrote():
    out = _run("""
const box = open(7, "t1");
send(box, "m1", "do A");
send(box, "m2", "then do B");
box.refused("m1", { unsure: false });
box.keep("do C instead");
box.refused("m2", { unsure: false });
return box.text;
""")

    assert out == "then do B\n\ndo C instead"


def test_a_message_the_server_gives_back_goes_above_those_sent_after_it():
    out = _run("""
const box = open(7, "t1");
send(box, "m2", "then do B");
box.takeBack({ id: "m1", threadId: "t1", text: "do A" });
box.refused("m2", { unsure: false });
return box.text;
""")

    assert out == "do A\n\nthen do B"


def test_only_a_message_that_may_have_arrived_is_unsure():
    out = _run("""
const box = open(7, "new");
const ids = (of) => of.unsure.map(({ id, threadId }) => [id, threadId]);
send(box, "m1", "refused");
box.refused("m1", { unsure: false });
send(box, "m2", "lost");
const onItsWay = ids(box);
const reloaded = ids(open(7, "new"));
box.refused("m2", { unsure: true });
const lost = [ids(box), ids(open(7, "new"))];
box.keep("");
return { onItsWay, reloaded, lost, emptied: ids(box), kept: kept() };
""")

    unsure = [["m2", "t1"]]
    assert out == {"onItsWay": [], "reloaded": unsure, "lost": [unsure, unsure], "emptied": [], "kept": {}}


@pytest.mark.parametrize(("typed", "left"), [("", ""), ("typed since", "typed since"), (None, "lost, rewritten")])
def test_a_message_that_had_arrived_leaves_the_box_unless_rewritten(typed, left):
    change = "box.keep('lost, rewritten');" if typed is None else f"if ({typed!r}) box.keep(`lost\n\n${{{typed!r}}}`);"
    out = _run(f"""
const box = open(7, "t1");
send(box, "m1", "lost");
box.refused("m1", {{ unsure: true }});
{change}
box.accepted("m1");
return [box.text, open(7, "t1").text, open(7, "t1").unsure.length];
""")

    assert out == [left, left, 0]


def test_opening_the_page_in_another_tab_leaves_a_message_on_its_way_to_the_tab_that_sent_it():
    out = _run("""
const sender = open(7, "new");
send(sender, "m1", "first");
const other = open(7, "new");
sender.accepted("m1");
return [other.text, kept()];
""")

    assert out == ["first", {}]


def test_moving_the_text_leaves_nothing_on_the_first_page():
    out = _run("""
const first = open(7, "new");
send(first, "m1", "on its way");
first.keep("typed");
first.moveTo("t1");
const moved = [open(7, "new").text, open(7, "t1").text];
first.accepted("m1");
return [...moved, kept()];
""")

    assert out == ["", "on its way\n\ntyped", {"daiv.unsent.7.t1": "typed"}]


def test_a_text_too_long_to_keep_leaves_no_older_version():
    out = _run(
        """
const box = open(7, "t1");
box.keep("look at this log:");
const before = open(7, "t1").text;
box.keep("look at this log:" + "x".repeat(300));
const tooLong = kept();
box.send({ id: "m1", threadId: "t1", text: box.text });
box.accepted("m1");
return [before, tooLong, kept()];
""",
        quota=200,
    )

    assert out == ["look at this log:", {}, {}]


def test_signing_out_deletes_only_that_persons_texts():
    others = {"daiv.unsent.70.new": "theirs", "daiv.sidebar.width": "320", "daiv:last-login-method": "passkey"}
    mine = {"daiv.unsent.7.new": "a", "daiv.unsent.7.t1": "b", "daiv.unsent.7.t1.m1": "{}"}

    out = _run(
        'submit({ signsOut: "7" }); const before = kept(); loadPage(); return [before, { ...storage }];',
        stored={**mine, **others},
    )

    before, after = out
    assert before == {**mine, "daiv.unsent.70.new": "theirs"}
    assert after.pop("daiv.unsent-signed-out.7")
    assert after == others


def test_signing_in_as_someone_else_confirms_the_sign_out():
    out = _run('submit({ signsOut: "7" }); loadPage("8"); return kept();', stored={"daiv.unsent.7.new": "a"})

    assert out == {}


def test_a_sign_out_that_failed_deletes_nothing_and_open_pages_keep_on():
    out = _run("""
const box = open(7, "t1");
box.keep("before");
submit({ signsOut: "7" });
loadPage("7");
const pending = Object.keys(storage).length;
now += 60_000;
loadPage("7");
box.keep("after");
loadPage();
return [pending, { ...storage }];
""")

    assert out == [2, {"daiv.unsent.7.t1": "after"}]


def test_a_sign_out_storage_has_no_room_to_note_deletes_at_once():
    out = _run('open(7, "t1").keep("x".repeat(180)); submit({ signsOut: "7" }); return kept();', quota=200)

    assert out == {}


def test_an_expired_sign_in_and_another_forms_submit_delete_nothing():
    stored = {"daiv.unsent.7.new": "a"}

    assert _run("submit({}); loadPage(); return { ...storage };", stored=stored) == stored


def test_a_page_left_open_across_a_sign_out_keeps_nothing_even_after_signing_in_again():
    out = _run("""
const left = open(7, "t1");
left.keep("before");
submit({ signsOut: "7" });
loadPage();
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
send(box, "m1", "x");
box.refused("m1", { unsure: true });
box.accepted("m1");
box.keep("y");
box.moveTo("t1");
submit({ signsOut: "7" });
loadPage();
return box.text;
""",
        blocked=True,
    )

    assert out == "y"
