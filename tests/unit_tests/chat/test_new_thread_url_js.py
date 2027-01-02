from django.urls import resolve

import pytest

from tests.unit_tests.chat.chat_stream_driver import run_chat_stream
from tests.unit_tests.jsdriver import requires_node

pytestmark = requires_node

BODY = """
const opened = [];
let streamed = 0;
sandbox.window.location.replace = (url) => opened.push(url);
const chat = registry.chat({ endpoint: "/api/chat" });
Object.assign(chat, {
  canSend: () => true,
  scrollToBottom: () => {},
  autosize: () => {},
  $nextTick: () => {},
  _postRun: async () => {
    openedBeforeTheAnswer = opened.length;
    const { status, reply } = payload;
    return { ok: status < 400, status, json: async () => reply, clone() { return this; } };
  },
  _streamRun: async () => { streamed += 1; return "finished"; },
});
await chat.submit("hi");
process.stdout.write(JSON.stringify({
  opened, openedBeforeTheAnswer, streamed, threadId: chat.thread.thread_id, refused: chat.firstTurnRefused,
}));
"""


def _send_first(reply: dict, *, status: int = 200) -> dict:
    return run_chat_stream(BODY, {"reply": reply, "status": status}, prelude="let openedBeforeTheAnswer = null;")


@pytest.mark.parametrize(
    "reply",
    [{"run_id": "r1"}, {"run_id": "r1", "queued": {"event_id": "e1", "run_id": "next-run", "position": "next"}}],
    ids=["started", "queued"],
)
def test_an_accepted_first_message_opens_its_session_page(reply):
    out = _send_first(reply)

    (url,) = out["opened"]
    match = resolve(url)
    assert (match.url_name, match.kwargs) == ("session_detail", {"thread_id": out["threadId"]})
    assert (out["openedBeforeTheAnswer"], out["streamed"]) == (0, 0)


def test_a_refused_first_message_stays_on_new_session():
    out = _send_first({"detail": "No such model"}, status=400)

    assert (out["opened"], out["refused"]) == ([], True)
