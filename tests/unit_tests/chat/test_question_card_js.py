"""Behavioral tests for the ask-the-user card in ``chat-stream.js``, driven under node."""

from __future__ import annotations

import json

import pytest

from automation.agent.questions import NO_PREFERENCE, QUESTION_DELIVERED, SKIP_ANSWER
from tests.unit_tests.chat.chat_stream_driver import CHAT_STREAM_JS, run_chat_stream
from tests.unit_tests.jsdriver import requires_node

pytestmark = requires_node

QUESTIONS = {
    "questions": [
        {
            "header": "Database",
            "question": "Which engine?",
            "options": [{"label": "PostgreSQL", "description": "p"}, {"label": "SQLite", "description": "s"}],
            "multi_select": False,
        },
        {
            "header": "Targets",
            "question": "Which apps?",
            "options": [{"label": "API", "description": "a"}, {"label": "UI", "description": "u"}],
            "multi_select": True,
        },
    ]
}


def _card(result=QUESTION_DELIVERED, args=None):
    return {
        "type": "tool_call",
        "id": "ask-1",
        "name": "ask_user_question",
        "args": json.dumps(QUESTIONS) if args is None else args,
        "result": result,
        "status": "done",
    }


BODY = """
const { turns, script } = payload;
const chat = registry.chat({ endpoint: "/api/chat", ...payload.config });
chat.turns = turns;
chat.thread = { thread_id: "t1", repo_id: "r", ref: "main" };
chat.$nextTick = (cb) => cb();
chat.scrollToBottom = () => {};
const sent = [];
chat.submit = async (text) => { sent.push(text); };
const seg = chat.turns[1].segments[0];
const out = {};
for (const step of script) {
  if (step.op === "toggle") chat.toggleQuestionOption(seg, step.qi, step.label);
  if (step.op === "unpick") chat.unpickQuestionOption(seg, step.qi, step.label);
  if (step.op === "type") chat.setQuestionText(seg, step.qi, step.value);
  if (step.op === "streaming") chat.streaming = step.value;
  if (step.op === "archived") chat.archived = step.value;
  if (step.op === "setDraft") chat.draftMessage = step.value;
  if (step.op === "answer") await chat.answerQuestion(seg);
  if (step.op === "skip") await chat.skipQuestion();
  if (step.op === "read") out[step.key] = {
    card: chat.isQuestionCard(seg),
    open: chat.isQuestionOpen(1),
    questions: chat.questionsOf(seg).length,
    answer: chat.composeAnswer(seg),
    canAnswer: chat.canAnswerQuestion(seg),
    highlighted: chat.questionsOf(seg).map((q, qi) =>
      (q.options || []).filter((o) => chat.isOptionSelected(seg, qi, o.label, 1)).map((o) => o.label)),
    draft: chat.draftMessage,
    answered: chat.isQuestionAnswered({ seg, turnIndex: 1 }),
    summary: chat.answeredSummary(seg, 1),
    canSend: chat.canSend("follow-up"),
  };
}
out.sent = sent;
process.stdout.write(JSON.stringify(out));
"""


def _drive(script, *, segment=None, extra_turns=(), config=None):
    turns = [
        {"id": "u-1", "role": "user", "segments": [{"type": "text", "content": "migrate"}]},
        {"id": "a-1", "role": "assistant", "segments": [segment or _card()]},
        *extra_turns,
    ]
    return run_chat_stream(BODY, {"turns": turns, "script": script, "config": config or {}})


def test_a_delivered_question_in_the_last_turn_is_an_open_card():
    out = _drive([{"op": "read", "key": "s"}])
    assert out["s"]["card"] is True
    assert out["s"]["open"] is True
    assert out["s"]["questions"] == 2


def test_a_failed_question_is_not_a_card():
    assert _drive([{"op": "read", "key": "s"}], segment=_card(result="Error: bad args"))["s"]["card"] is False


def test_half_streamed_args_parse_to_no_questions():
    assert _drive([{"op": "read", "key": "s"}], segment=_card(args='{"questions": [{"hea'))["s"]["questions"] == 0


def test_the_card_closes_while_a_run_is_in_flight_or_once_the_user_replied():
    assert _drive([{"op": "streaming", "value": True}, {"op": "read", "key": "s"}])["s"]["open"] is False
    reply = {"id": "u-2", "role": "user", "segments": [{"type": "text", "content": "x"}]}
    assert _drive([{"op": "read", "key": "s"}], extra_turns=[reply])["s"]["open"] is False


def test_archiving_closes_the_card_and_the_composer():
    out = _drive([{"op": "read", "key": "before"}, {"op": "archived", "value": True}, {"op": "read", "key": "after"}])
    assert (out["before"]["open"], out["before"]["canSend"]) == (True, True)
    assert (out["after"]["open"], out["after"]["canSend"], out["after"]["answered"]) == (False, False, False)


@pytest.mark.parametrize(("read_only", "usable"), [(True, False), (False, True)])
def test_a_read_only_session_closes_the_card_and_the_composer(read_only, usable):
    out = _drive([{"op": "read", "key": "s"}], config={"readOnly": read_only})
    assert (out["s"]["open"], out["s"]["canSend"]) == (usable, usable)


def test_answer_composes_one_line_per_question():
    out = _drive([
        {"op": "toggle", "qi": 0, "label": "PostgreSQL"},
        {"op": "toggle", "qi": 0, "label": "SQLite"},
        {"op": "toggle", "qi": 1, "label": "API"},
        {"op": "toggle", "qi": 1, "label": "UI"},
        {"op": "read", "key": "s"},
    ])
    assert out["s"]["highlighted"] == [["SQLite"], ["API", "UI"]]
    assert out["s"]["answer"] == "**Database** — SQLite\n**Targets** — API, UI"


def test_clicking_the_picked_option_of_a_single_choice_question_clears_it():
    out = _drive([
        {"op": "toggle", "qi": 0, "label": "SQLite"},
        {"op": "unpick", "qi": 0, "label": "PostgreSQL"},
        {"op": "read", "key": "kept"},
        {"op": "unpick", "qi": 0, "label": "SQLite"},
        {"op": "toggle", "qi": 1, "label": "API"},
        {"op": "unpick", "qi": 1, "label": "API"},
        {"op": "read", "key": "cleared"},
    ])
    assert out["kept"]["highlighted"] == [["SQLite"], []]
    assert out["cleared"]["highlighted"] == [[], ["API"]]


def test_typed_text_wins_over_a_selection():
    out = _drive([
        {"op": "toggle", "qi": 0, "label": "SQLite"},
        {"op": "type", "qi": 0, "value": "  MariaDB  "},
        {"op": "type", "qi": 1, "value": "all of them"},
        {"op": "read", "key": "s"},
    ])
    assert out["s"]["answer"] == "**Database** — MariaDB\n**Targets** — all of them"


def test_an_unanswered_question_is_sent_as_no_preference():
    out = _drive([{"op": "toggle", "qi": 0, "label": "SQLite"}, {"op": "answer"}])
    assert out["sent"] == [f"**Database** — SQLite\n**Targets** — {NO_PREFERENCE}"]


def test_a_card_with_nothing_answered_blocks_the_answer():
    out = _drive([{"op": "type", "qi": 0, "value": "   "}, {"op": "answer"}, {"op": "read", "key": "s"}])
    assert out["s"]["canAnswer"] is False
    assert out["sent"] == []


def test_skip_sends_the_skip_message_whatever_is_selected():
    out = _drive([{"op": "toggle", "qi": 0, "label": "SQLite"}, {"op": "skip"}])
    assert out["sent"] == [SKIP_ANSWER]


def test_skip_does_nothing_while_a_run_is_in_flight():
    assert _drive([{"op": "streaming", "value": True}, {"op": "skip"}])["sent"] == []


def test_answer_sends_through_the_composer():
    out = _drive([
        {"op": "toggle", "qi": 0, "label": "SQLite"},
        {"op": "toggle", "qi": 1, "label": "UI"},
        {"op": "answer"},
    ])
    assert out["sent"] == ["**Database** — SQLite\n**Targets** — UI"]


def test_answering_a_question_leaves_a_pre_existing_draft_untouched():
    out = _drive([
        {"op": "setDraft", "value": "unrelated draft"},
        {"op": "toggle", "qi": 0, "label": "SQLite"},
        {"op": "toggle", "qi": 1, "label": "UI"},
        {"op": "answer"},
        {"op": "read", "key": "s"},
    ])
    assert out["sent"] == ["**Database** — SQLite\n**Targets** — UI"]
    assert out["s"]["draft"] == "unrelated draft"


def _reply(content):
    return {"id": "u-2", "role": "user", "segments": [{"type": "text", "content": content}]}


def test_an_answered_card_highlights_the_options_its_reply_names():
    out = _drive([{"op": "read", "key": "s"}], extra_turns=[_reply("**Database** — SQLite\n**Targets** — API, UI")])
    assert out["s"]["highlighted"] == [["SQLite"], ["API", "UI"]]


def test_an_answered_card_highlights_nothing_for_a_free_text_reply():
    reply = _reply("**Database** — MariaDB\n**Targets** — API, and the worker")
    assert _drive([{"op": "read", "key": "s"}], extra_turns=[reply])["s"]["highlighted"] == [[], []]


def test_an_answered_card_highlights_nothing_when_the_reply_was_typed_in_the_composer():
    out = _drive(
        [{"op": "toggle", "qi": 0, "label": "SQLite"}, {"op": "read", "key": "s"}], extra_turns=[_reply("use sqlite")]
    )
    assert out["s"]["highlighted"] == [[], []]


def test_answered_question_summarises_the_choices():
    out = _drive([{"op": "read", "key": "s"}], extra_turns=[_reply("**Database** — PostgreSQL\n**Targets** — API, UI")])
    assert out["s"]["answered"] is True
    assert out["s"]["summary"] == "Database · PostgreSQL · Targets · API, UI"


def test_an_open_or_refused_question_is_not_answered():
    reply = _reply("**Database** — PostgreSQL\n**Targets** — API, UI")
    assert _drive([{"op": "read", "key": "s"}])["s"]["answered"] is False
    refused = _drive([{"op": "read", "key": "s"}], segment=_card(result="Error: bad args"), extra_turns=[reply])
    assert refused["s"]["answered"] is False


def test_the_js_knows_the_delivery_text_the_tool_returns():
    assert json.dumps(QUESTION_DELIVERED) in CHAT_STREAM_JS.read_text()


@pytest.mark.parametrize("text", [NO_PREFERENCE, SKIP_ANSWER])
def test_the_js_knows_the_answer_texts_the_prompt_names(text):
    assert json.dumps(text, ensure_ascii=False) in CHAT_STREAM_JS.read_text()
