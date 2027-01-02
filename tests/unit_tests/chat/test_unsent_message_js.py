"""What the message box keeps in the browser, and when it lets go, driven through the real chat component."""

from __future__ import annotations

import pytest

from tests.unit_tests.chat.chat_stream_driver import REACTIVITY, run_chat_stream
from tests.unit_tests.chat.transcript_fixtures import asst, question, user
from tests.unit_tests.jsdriver import BROWSER_STORAGE, requires_node

pytestmark = requires_node

PRELUDE = (
    REACTIVITY
    + BROWSER_STORAGE
    + """
const storage = browserStorage(payload.stored);
const posted = [];
// The messages the server has, which a page asks about when an answer to one was lost; null while it can't be asked.
let taken = {};
const ask = (url) => {
  if (!taken) throw new Error("offline");
  const found = taken[new URL(url, "http://daiv").searchParams.get("message_id")];
  return { ok: Boolean(found), status: found ? 200 : 404, json: async () => found };
};
const post = ({ body }) => new Promise((resolve, reject) => posted.push({ ...JSON.parse(body), resolve, reject }));
"""
)

BODY = """
Object.defineProperty(sandbox.window, "localStorage", {
  get: () => { if (payload.blocked) throw new Error("storage blocked"); return storage; },
});
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const left = [];
sandbox.window.location.replace = (url) => left.push(url);
sandbox.window.location.assign = (url) => left.push(url);
const toasts = [];
sandbox.window.showToast = (text) => toasts.push(text);
let navigation = "navigate";
sandbox.window.performance = { getEntriesByType: () => [{ type: navigation }] };
// Opening a page again is what a reload does: a new component over the same storage.
const open = (threadId = null, config = {}) => {
  const thread = threadId ? { thread_id: threadId, repo_id: "r", ref: "main" } : null;
  const chat = reactive(registry.chat({
    endpoint: "/api/chat", batchEndpoint: "/api/chat/batches", cancelEndpoint: "/cancel", sessionsUrl: "/sessions/",
    sentMessageEndpoint: "/api/chat/sent-message",
    maxChatRepos: 5, maxHandoffRepos: 20, userId: "7", thread, ...config,
  }));
  Object.assign(chat, { scrollToBottom: () => {}, autosize: () => {}, $refs: {}, $nextTick: (cb) => cb?.() });
  chat._streamRun = async () => "finished";
  chat.$watch = watchOn(chat);
  chat.init();
  clearInterval(chat._nowTimer);
  if (!thread) chat.applyRepoSelection([{ repo_id: "r", ref: "main" }]);
  return chat;
};
const box = (threadId) => open(threadId).draftMessage;
const lastSent = () => ({ threadId: posted.at(-1).threadId, id: posted.at(-1).messages.at(-1).id });
// Each message sent waits here until the scenario answers it.
const answer = async (status, body = {}) => {
  const { resolve, reject } = posted.shift();
  if (status === 0) reject(new Error("offline"));
  else resolve({ ok: status < 400, status, json: async () => body, clone() { return this; } });
  await tick();
};
const result = await (async () => { __SCENARIO__ })();
process.stdout.write(JSON.stringify(result));
"""

GLOBALS = (
    "surfaceGroup: { join: () => () => {} }, requestAnimationFrame: (cb) => cb(), cancelAnimationFrame: () => {},"
    " setTimeout, fetch: async (url, options) => (options.method === 'POST' ? post(options) : ask(url)),"
)


def _run(scenario: str, *, blocked: bool = False, **payload):
    return run_chat_stream(
        BODY.replace("__SCENARIO__", scenario),
        {"stored": {}, "blocked": blocked, **payload},
        prelude=PRELUDE,
        extra_globals=GLOBALS,
    )


def test_each_page_gets_back_only_its_own_text():
    out = _run("""
open().draftMessage = "for a new session";
const first = box("t1");
open("t1").draftMessage = "for t1";
return [first, box("t1"), box("t2"), box()];
""")

    assert out == ["", "for t1", "", "for a new session"]


def test_an_emptied_box_stays_empty():
    assert _run('const chat = open("t1"); chat.draftMessage = "x"; chat.draftMessage = ""; return box("t1");') == ""


def test_a_command_picked_from_the_menu_is_kept():
    assert _run('open("t1").selectSlashCommand({ name: "plan" }); return box("t1");') == "/plan "


def test_a_message_taken_back_by_stop_is_kept():
    out = _run("""
const chat = open("t1");
chat.turns = [{ id: "h1", role: "user", segments: [{ type: "text", content: "do it" }] },
              { id: "a1", role: "assistant", segments: [], streaming: true }];
chat._activeRun = { threadId: "t1", runId: "r1" };
chat.stop();
await answer(200);
chat.dispatch({ type: "RUN_ERROR", code: "run_withdrawn" }, chat.turns[1], Date.now());
return [chat.draftMessage, box("t1")];
""")

    assert out == ["do it", "do it"]


SEND_IN_SESSION = """
const chat = open("t1", { sessionLive: false });
chat.waitingSince = payload.waiting;
chat.draftMessage = "first";
chat.submit();
const onItsWay = [chat.draftMessage, box("t1")];
if (payload.typed !== null) {
  chat.draftMessage = "x";
  chat.draftMessage = payload.typed;
}
const meanwhile = box("t1");
await answer(payload.status);
return { onItsWay, meanwhile, box: chat.draftMessage, kept: box("t1") };
"""

WAITING = pytest.mark.parametrize("waiting", ["", "2026-11-02T10:00:00Z"], ids=["idle", "busy"])


@WAITING
@pytest.mark.parametrize(
    ("typed", "meanwhile", "left"),
    [(None, "first", ""), ("second", "first\n\nsecond", "second"), ("", "first", "")],
    ids=["nothing-typed", "typed", "typed-and-emptied"],
)
def test_an_accepted_message_is_forgotten_and_what_was_typed_meanwhile_is_kept(waiting, typed, meanwhile, left):
    out = _run(SEND_IN_SESSION, waiting=waiting, typed=typed, status=200)

    assert out == {"onItsWay": ["", "first"], "meanwhile": meanwhile, "box": left, "kept": left}


@WAITING
@pytest.mark.parametrize("status", [0, 400, 401, 403, 500])
@pytest.mark.parametrize(("typed", "back"), [(None, "first"), ("second", "first\n\nsecond")])
def test_a_message_that_fails_to_send_is_back_in_the_box_and_kept(waiting, status, typed, back):
    out = _run(SEND_IN_SESSION, waiting=waiting, typed=typed, status=status)

    assert (out["box"], out["kept"]) == (back, back)


@pytest.mark.parametrize("answered", ["", "posted.reverse();"], ids=["first-first", "second-first"])
def test_two_messages_that_fail_to_send_come_back_in_order(answered):
    out = _run(f"""
const chat = open("t1");
chat.draftMessage = "do A";
chat.submit();
chat.draftMessage = "then do B";
chat.submit();
{answered}
await answer(0);
await answer(0);
return [chat.draftMessage, box("t1")];
""")

    assert out == ["do A\n\nthen do B"] * 2


@pytest.mark.parametrize("status", [0, 502])
@WAITING
def test_a_message_whose_answer_was_lost_is_sent_once(waiting, status):
    out = _run(
        """
const chat = open("t1", { sessionLive: false });
let streamed = 0;
chat._streamRun = async () => { streamed += 1; return "finished"; };
chat.waitingSince = payload.waiting;
chat.draftMessage = "first";
chat.submit();
taken = { [lastSent().id]: payload.waiting ? { queued: { event_id: "e1", run_id: "r2" } } : {} };
await answer(payload.status);
return { box: chat.draftMessage, kept: box("t1"), toasts, streamed, queued: chat.queuedRunId };
""",
        waiting=waiting,
        status=status,
    )

    followed = {"streamed": 0, "queued": "r2"} if waiting else {"streamed": 1, "queued": ""}
    assert out == {"box": "", "kept": "", "toasts": [], **followed}


def test_sending_again_a_message_the_session_has_takes_it_out_of_the_box():
    out = _run("""
const chat = open("t1");
chat.draftMessage = "first";
chat.submit();
const { id } = lastSent();
taken = null;
await answer(0);
const offered = chat.draftMessage;
chat.draftMessage = "first\\n\\nand then";
taken = { [id]: {} };
chat.submit();
await tick();
return [offered, posted.map(({ messages }) => messages.at(-1).content), chat.draftMessage];
""")

    assert out == ["first", ["and then"], ""]


def test_a_sent_message_spares_what_another_tab_typed_since():
    out = _run("""
const sender = open("t1");
const other = open("t1");
sender.draftMessage = "sent";
other.draftMessage = "typed last";
sender.submit();
await answer(200);
return box("t1");
""")

    assert out == "typed last"


@pytest.mark.parametrize("status", [200, 403])
def test_an_answered_question_leaves_the_text_in_the_box(status):
    out = _run(
        """
const chat = open("t1");
chat.turns = payload.turns;
chat.draftMessage = "for later";
chat.setQuestionText(chat.turns[1].segments[0], 0, "Retry");
chat.answerQuestion(chat.turns[1].segments[0]);
await answer(payload.status);
return [chat.draftMessage, box("t1")];
""",
        turns=[user("u1"), asst("a1", question("q1"))],
        status=status,
    )

    assert out == ["for later", "for later"]


FIRST_MESSAGE = """
const chat = open();
chat.draftMessage = "first";
chat.submit();
if (payload.typed) chat.draftMessage = payload.typed;
await answer(payload.status);
return { left: left.length, box: chat.draftMessage, newSession: box(), session: box(chat.thread.thread_id) };
"""


@pytest.mark.parametrize("typed", ["", "second"])
def test_text_typed_during_the_first_message_goes_to_its_session(typed):
    out = _run(FIRST_MESSAGE, typed=typed, status=200)

    assert out == {"left": 1, "box": typed, "newSession": "", "session": typed}


@pytest.mark.parametrize("before", ["", "also fi"])
def test_text_typed_while_the_session_page_opens_goes_to_it_too(before):
    out = _run(
        """
const chat = open();
chat.draftMessage = "first";
chat.submit();
chat.draftMessage = payload.before;
await answer(200);
chat.draftMessage = "also fix the docs";
return [box(), box(chat.thread.thread_id)];
""",
        before=before,
    )

    assert out == ["", "also fix the docs"]


def test_a_second_message_accepted_while_the_session_page_opens_is_forgotten():
    out = _run("""
const chat = open();
chat.draftMessage = "first";
chat.submit();
chat.draftMessage = "second";
chat.submit();
await answer(200);
const onItsWay = box(chat.thread.thread_id);
await answer(200);
return [onItsWay, box(), box(chat.thread.thread_id)];
""")

    assert out == ["second", "", ""]


LOST_FIRST_MESSAGE = """
let chat = open();
chat.draftMessage = "first";
chat.submit();
const sent = lastSent();
const session = `/dashboard/sessions/${sent.threadId}/`;
"""


@pytest.mark.parametrize("status", [0, 502, 504])
def test_a_first_message_whose_answer_was_lost_opens_its_session(status):
    out = _run(
        LOST_FIRST_MESSAGE
        + """
taken = { [sent.id]: {} };
await answer(payload.status);
return [left.length === 1 && left[0] === session, box(), box(sent.threadId), toasts];
""",
        status=status,
    )

    assert out == [True, "", "", []]


@pytest.mark.parametrize("reload", [False, True])
def test_a_first_message_found_when_sent_again_opens_its_session(reload):
    out = _run(
        LOST_FIRST_MESSAGE
        + """
taken = null;
await answer(0);
const offered = chat.draftMessage;
if (payload.reload) chat = open();
chat.draftMessage += "\\n\\nand then";
taken = { [sent.id]: {} };
chat.submit();
await tick();
return [offered, posted.length, left.length === 1 && left[0] === session, box(), box(sent.threadId)];
""",
        reload=reload,
    )

    assert out == ["first", 0, True, "", "and then"]


@pytest.mark.parametrize("reload", [False, True])
def test_a_first_message_that_never_arrived_is_sent_again_as_the_same_one(reload):
    out = _run(
        LOST_FIRST_MESSAGE
        + """
if (!payload.reload) await answer(0);
else { posted.length = 0; navigation = "reload"; chat = open(); await tick(); }
const offered = chat.draftMessage;
chat.submit();
await tick();
const again = lastSent();
return [offered, again.threadId === sent.threadId && again.id === sent.id, left];
""",
        reload=reload,
    )

    assert out == ["first", True, []]


@pytest.mark.parametrize(("how", "opened"), [("reload", True), ("navigate", False)])
def test_only_a_reload_of_new_session_follows_the_first_message(how, opened):
    out = _run(
        LOST_FIRST_MESSAGE
        + """
taken = { [sent.id]: {} };
navigation = payload.how;
chat = open();
await tick();
return [chat.draftMessage, left.length === 1 && left[0] === session, box()];
""",
        how=how,
    )

    assert out == ["", opened, ""]


@pytest.mark.parametrize("status", [0, 400, 502])
@pytest.mark.parametrize("first_fails", ["before", "after"])
def test_a_second_message_accepted_without_the_first_opens_the_session(status, first_fails):
    out = _run(
        LOST_FIRST_MESSAGE
        + """
chat.applyAgentSelection({ model: "p:m", thinking_level: "high" });
chat.draftMessage = "second";
chat.submit();
const { agent_model, agent_thinking_level } = posted[1].forwardedProps;
if (payload.firstFails === "after") posted.reverse();
for (const _ of [1, 2]) await answer(posted[0].messages.at(-1).content === "first" ? payload.status : 200);
return {
  opened: left.length === 1 && left[0] === session, model: [agent_model, agent_thinking_level],
  newSession: box(), session: box(sent.threadId),
};
""",
        status=status,
        firstFails=first_fails,
    )

    assert out == {"opened": True, "model": ["p:m", "high"], "newSession": "", "session": "first"}


@pytest.mark.parametrize("status", [0, 400, 404])
def test_a_first_message_that_fails_waits_on_new_session(status):
    out = _run(FIRST_MESSAGE, typed="", status=status)

    assert out == {"left": 0, "box": "first", "newSession": "first", "session": ""}


@pytest.mark.parametrize(
    ("status", "typed", "kept"), [(202, "", ""), (202, "do it again", "do it again"), (400, "", "do it")]
)
def test_an_accepted_hand_off_is_forgotten(status, typed, kept):
    out = _run(
        """
const chat = open(null, { workspaceMode: "handoff" });
chat.draftMessage = "do it";
chat.submit();
if (payload.typed) chat.draftMessage = payload.typed;
await answer(payload.status, { batch_id: "b1" });
return [chat.draftMessage, box()];
""",
        status=status,
        typed=typed,
    )

    assert out == [kept, kept]


def test_a_message_is_typed_and_sent_with_storage_blocked():
    out = _run(
        """
const chat = open("t1");
chat.draftMessage = "first";
const typed = chat.draftMessage;
chat.submit();
const sent = posted.length;
await answer(200);
return { typed, sent, box: chat.draftMessage };
""",
        blocked=True,
    )

    assert out == {"typed": "first", "sent": 1, "box": ""}
