"""``skill-upload.js``, the upload form of a skill, driven under node."""

from __future__ import annotations

from typing import Any

from tests.unit_tests.jsdriver import requires_node, run_node
from tests.unit_tests.test_template_comments import DAIV_DIR

pytestmark = requires_node

SOURCE = str(DAIV_DIR / "skills" / "static" / "skills" / "js" / "skill-upload.js")
MAX_BYTES = 10
UNREACHABLE = "Couldn’t reach DAIV. Check your connection and upload again."

# `answers` holds one answer per request: a body, "offline", "html", or `late`, a body the "answer" step lets through.
HARNESS = """
import { readFileSync } from "node:fs";
import vm from "node:vm";

const { source, maxBytes, answers, steps } = JSON.parse(readFileSync(0, "utf8"));
const requests = [], focused = [], late = [], components = {}, listeners = {};
let visited = "", chosen = 0;
const element = (name) => ({ focus: () => focused.push(name), click: () => (chosen += 1), open: false });
const file = ([name, size]) => ({ name, size, slice: (from, to) => ({ name, size: Math.min(to, size) - from }) });
const sandbox = {
  console, Promise, Object, Error,
  window: { addEventListener: (name, fn) => (listeners[name] = fn), removeEventListener() {},
    location: { assign: (url) => (visited = url) } },
  document: { addEventListener: (name, fn) => fn() },
  Alpine: { data: (name, make) => (components[name] = make), raw: (value) => value },
  FormData: class {
    parts = {};
    constructor(form) { if (form) this.parts = { ...form.fields }; }
    get(name) { return this.parts[name]; }
    append(name, value) { this.parts[name] = value; }
  },
  fetch: async (url, { body }) => {
    const { zip, ...fields } = body.parts;
    requests.push({ url, zip: [zip.name, zip.size], fields });
    const answer = answers.shift();
    if (answer === "offline") throw new TypeError("Failed to fetch");
    if (answer?.late) await new Promise((resolve) => late.push(resolve));
    return { json: async () => { if (answer === "html") throw new SyntaxError("<"); return answer?.late ?? answer; } };
  },
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(source, "utf8"), sandbox);

const settle = () => new Promise((resolve) => setImmediate(resolve));
const form = components.skillUpload("/check/", maxBytes, "user");
const watchers = {};
form.$watch = (name, fn) => (watchers[name] = fn);
form.$root = { action: "/upload/", get fields() {
  // A disabled control isn't sent.
  return { csrfmiddlewaretoken: "token", replaces_skill: "7", ...(form.uploading ? {} : { scope: form.scope }) };
} };
form.$refs = Object.fromEntries(["input", "box", "result", "failure", "needs"].map((name) => [name, element(name)]));
form.$nextTick = (fn) => fn();
form.init();
const states = [];
for (const [step, ...args] of steps) {
  if (step === "take") form.take(args.map(file));
  else if (step === "answer") late.shift()();
  else if (step === "restored") listeners.pageshow({ persisted: true });
  else if (step === "scope") { form.scope = args[0]; watchers.scope(args[0]); }
  else form[step]();
  await settle();
  states.push({ state: form.state, file: form.file?.name ?? null, result: form.result, failure: form.failure,
    uploading: form.uploading, progress: form.progress, notices: form.notices, button: form.button });
}
process.stdout.write(JSON.stringify({ states, requests, focused, visited, chosen, needsOpen: form.$refs.needs.open }));
"""


def _scope(*, passed: bool = True, result: str = "ok", **answer) -> dict[str, Any]:
    return {"passed": passed, "result": result, "notices": "", "button": "Upload", "zip_at_fault": not passed, **answer}


def _answer(*, failure: str = "", everyone: dict[str, Any] | None = None, **answer) -> dict[str, Any]:
    answers = {"user": _scope(**answer)} | ({"global": everyone} if everyone else {})
    return {"answers": answers, "failure": failure}


def drive(steps: list[list[Any]], answers: list[Any]) -> dict[str, Any]:
    return run_node(HARNESS, {"source": SOURCE, "maxBytes": MAX_BYTES, "answers": answers, "steps": steps})


TAKE = ["take", ["demo.zip", 8]]


def test_a_chosen_zip_is_checked_and_its_result_takes_focus():
    result = drive([TAKE, ["answer"]], [{"late": _answer()}])

    checking, passed = result["states"]
    assert (checking["state"], checking["progress"]) == ("checking", "Checking demo.zip…")
    assert (passed["state"], passed["result"]) == ("passed", "ok")
    assert result["requests"] == [
        {"url": "/check/", "zip": ["demo.zip", 8], "fields": {"csrfmiddlewaretoken": "token"}}
    ]
    assert result["focused"] == ["result"]
    assert not result["needsOpen"]


def test_a_zip_over_the_limit_is_sent_no_further_than_shows_it_is():
    assert drive([["take", ["big.zip", 5000]]], [_answer(passed=False)])["requests"][0]["zip"] == [
        "big.zip",
        MAX_BYTES + 1,
    ]


def test_a_refusal_opens_the_requirements_and_can_t_be_uploaded():
    result = drive([TAKE, ["upload"]], [_answer(passed=False, result="No.")])

    assert (result["states"][0]["state"], result["states"][0]["result"]) == ("refused", "No.")
    assert result["needsOpen"]
    assert len(result["requests"]) == 1


def test_a_second_choice_voids_the_answer_to_the_first():
    answers = [{"late": _answer(result="first")}, {"late": _answer(result="second")}]
    result = drive([TAKE, ["take", ["other.zip", 4]], ["answer"], ["answer"]], answers)

    assert [state["result"] for state in result["states"]] == ["", "", "", "second"]
    assert result["states"][-1]["file"] == "other.zip"


def test_one_press_uploads_the_checked_file_with_the_version_shown():
    result = drive([TAKE, ["upload"], ["upload"]], [_answer(), {"url": "/skills/1/"}])

    assert len(result["requests"]) == 2
    assert result["requests"][1] == {
        "url": "/upload/",
        "zip": ["demo.zip", 8],
        "fields": {"csrfmiddlewaretoken": "token", "replaces_skill": "7", "scope": "user"},
    }
    assert result["visited"] == "/skills/1/"
    assert result["states"][-1]["uploading"]


def test_an_upload_that_stored_nothing_keeps_the_file_and_focuses_why():
    result = drive([TAKE, ["upload"], ["upload"]], [_answer(), _answer(failure="Changed."), {"url": "/skills/1/"}])

    failed = result["states"][1]
    assert (failed["state"], failed["file"], failed["failure"], failed["uploading"]) == (
        "passed",
        "demo.zip",
        "Changed.",
        False,
    )
    assert result["focused"] == ["result", "failure"]
    assert result["visited"] == "/skills/1/"


def test_an_upload_that_reaches_no_daiv_keeps_the_file():
    for answer in ("offline", "html"):
        result = drive([TAKE, ["upload"]], [_answer(), answer])

        assert result["states"][-1]["failure"] == UNREACHABLE
        assert (result["states"][-1]["state"], result["states"][-1]["file"]) == ("passed", "demo.zip")
        assert result["focused"][-1] == "failure"


def test_a_check_that_reaches_no_daiv_keeps_the_file_and_the_next_press_checks_it():
    result = drive([TAKE, ["upload"]], ["offline", _answer()])

    lost, passed = result["states"]
    assert (lost["state"], lost["file"], lost["failure"]) == ("unchecked", "demo.zip", UNREACHABLE)
    assert (passed["state"], passed["file"], passed["failure"]) == ("passed", "demo.zip", "")
    assert [request["url"] for request in result["requests"]] == ["/check/", "/check/"]
    assert result["focused"] == ["failure", "result"]


def test_choosing_another_drops_the_first_and_opens_the_chooser():
    result = drive([TAKE, ["chooseAnother"]], [_answer()])

    assert (result["states"][-1]["state"], result["states"][-1]["file"]) == ("empty", None)
    assert result["chosen"] == 1
    assert result["focused"][-1] == "box"


def test_no_file_changes_nothing_and_going_back_unlocks_the_form():
    result = drive([TAKE, ["take"], ["upload"], ["restored"]], [_answer(), {"url": "/skills/1/"}])

    assert result["states"][1] == result["states"][0]
    assert not result["states"][-1]["uploading"]


def test_whom_it_is_for_switches_the_answer_at_once_and_goes_with_the_upload():
    checked = _answer(
        passed=False,
        zip_at_fault=False,
        result="50 skills",
        everyone=_scope(notices="2 members", button="Replace for everyone"),
    )
    result = drive([TAKE, ["upload"], ["scope", "global"], ["upload"]], [checked, {"url": "/skills/1/"}])

    refused, _, switched, _ = result["states"]
    assert (refused["state"], refused["result"], refused["notices"]) == ("refused", "50 skills", "")
    assert (switched["state"], switched["result"]) == ("passed", "ok")
    assert (switched["notices"], switched["button"]) == ("2 members", "Replace for everyone")
    assert [request["url"] for request in result["requests"]] == ["/check/", "/upload/"]
    assert result["requests"][1]["fields"]["scope"] == "global"
    assert result["focused"] == ["result"]
    assert not result["needsOpen"]


def test_a_switch_drops_why_the_upload_for_the_other_failed_but_not_an_unreached_check():
    failed = drive(
        [TAKE, ["upload"], ["scope", "global"]],
        [_answer(everyone=_scope()), _answer(failure="Changed.", everyone=_scope())],
    )
    lost = drive([TAKE, ["scope", "global"]], ["offline"])

    assert [state["failure"] for state in failed["states"]] == ["", "Changed.", ""]
    assert lost["states"][-1]["failure"] == UNREACHABLE


def test_a_check_without_an_answer_for_everyone_falls_back_to_the_person_s_own():
    result = drive([["scope", "global"], TAKE, ["upload"]], [_answer(), {"url": "/skills/1/"}])

    assert result["states"][1]["state"] == "passed"
    assert result["requests"][1]["fields"]["scope"] == "user"
