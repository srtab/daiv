"""Behavioral tests for ``buildRunBlocks`` in ``transcript-blocks.js``, under node."""

from __future__ import annotations

import pytest

from tests.unit_tests.chat.transcript_driver import run_transcript
from tests.unit_tests.chat.transcript_fixtures import (
    ENDED,
    STORED_SHOT,
    asst,
    bash,
    delegate,
    edit,
    enriched_leg,
    gitlab,
    grep,
    mcp_server,
    publish,
    question,
    read,
    refused_question,
    screenshot,
    setup_listing,
    setup_step,
    started_leg,
    status_turn,
    subagent,
    text,
    thinking,
    tool_call,
    user,
)
from tests.unit_tests.jsdriver import requires_node

pytestmark = requires_node

BUILD = "buildRunBlocks(vars.turns, {inFlight: vars.inFlight, latestArtifactsById: new Map(), mcpRows: vars.servers})"

KEYS = """((blocks) => {
  const keys = [];
  const add = (items) => items.forEach((item) => {
    keys.push(item.key);
    if (item.kind === "group") item.steps.forEach((step) => keys.push(step.key));
  });
  blocks.forEach((b) => { keys.push(b.key); add(b.items); add(b.endingText); add(b.cards); add(b.endingTail); });
  return keys;
})"""


def _blocks(turns, *, in_flight=False, servers=(), labels=None):
    rows = [mcp_server(name) for name in servers]
    return run_transcript(BUILD, {"turns": turns, "inFlight": in_flight, "servers": rows}, labels=labels)


def _group_line(segs, servers=()):
    (group,) = _blocks([user("u1"), asst("a1", *segs)], in_flight=True, servers=servers)[0]["items"]
    return group["line"]


def _keys(turns):
    return run_transcript(f"{KEYS}({BUILD})", {"turns": turns, "inFlight": False, "servers": []})


def _kinds(items):
    return [i["kind"] for i in items]


def check_jobs(call_id):
    return tool_call(call_id, "check_delegated_jobs", {"batch_id": "b1"}, result='{"jobs": []}')


def timed_thought(seg_id, ms):
    return {"type": "thinking", "id": seg_id, "content": "x", "status": "done", "startedAt": 1000, "endedAt": 1000 + ms}


def test_text_splits_steps_into_groups_and_a_lone_step_is_not_wrapped():
    turns = [user("u1"), asst("a1", read("c1"), text("x"), read("c2"), bash("c3"), thinking())]
    blocks = _blocks(turns, in_flight=True)
    assert [i["kind"] for i in blocks[0]["items"]] == ["step", "text", "group"]


def test_finished_run_folds_and_ending_is_everything_after_the_last_step():
    blocks = _blocks([user("u1"), asst("a1", read("c1"), read("c2"), text("answer"))])
    b = blocks[0]
    assert b["folded"] and _kinds(b["endingText"]) == ["text"] and b["endingTail"] == [] and b["stats"]["steps"] == 2


def test_live_run_does_not_fold():
    assert _blocks([user("u1"), asst("a1", read("c1"), read("c2"), streaming=True)])[0]["folded"] is False


def test_special_calls_are_not_steps():
    blocks = _blocks([user("u1"), asst("a1", read("c1"), publish("p1"), read("c2"), question("q1"))])
    assert blocks[0]["stats"]["steps"] == 2 and blocks[0]["endingTail"][-1]["kind"] == "question"


def test_folded_run_hoists_its_artifacts_below_the_ending():
    b = _blocks([user("u1"), asst("a1", read("c1"), publish("p1"), read("c2"), text("done"))])[0]
    assert [i["kind"] for i in b["items"]] == ["step", "special", "step"]
    assert [i["kind"] for i in b["cards"]] == ["artifacts"]


def test_failed_and_stopped_runs_fold_with_the_marker_after():
    b = _blocks([user("u1"), asst("a1", read("c1"), grep("c2", status="error")), status_turn("failed")])[0]
    assert b["folded"] and b["stats"]["failed"] == 1 and len(b["statuses"]) == 1


def test_group_line_counts_failures_and_sums_line_counts():
    line = _group_line([edit("c1", "a\n", "b\nc\n"), bash("c2", exit_code=1)])
    assert (line["text"], line["failed"], line["added"], line["removed"]) == ("Edited 1 file, ran 1 command", 1, 2, 1)


def test_keys_are_unique_and_stable_without_segment_ids():
    turns = [user("u1"), asst("a1", thinking(), thinking(), text("x"))]
    first, second = _keys(turns), _keys(turns)
    assert first == second and len(first) == len(set(first))


def test_legacy_turns_without_timestamps_or_results_build():
    b = _blocks([user("u1", started_at=None), asst("a1", read("c1", result=None, status="error"))])[0]
    assert b["startedAt"] is None and b["folded"] is True


def test_pending_prompt_is_its_own_block_without_items():
    blocks = _blocks([user("u1"), asst("a1", text("ok")), user("u2", pending=True)])
    assert blocks[-1]["anchor"]["pending"] and blocks[-1]["items"] == []


def test_a_publish_after_the_last_step_shows_only_in_the_cards_and_the_ending_splits_text_from_the_rest():
    b = _blocks([user("u1"), asst("a1", read("c1"), read("c2"), publish("p1"), delegate("d1"), text("done"))])[0]
    assert _kinds(b["endingText"]) == ["text"] and b["endingTail"] == []
    assert _kinds(b["cards"]) == ["delegated", "artifacts"]
    assert [len(card["items"]) for card in b["cards"][1:]] == [1]


def test_a_folded_runs_closing_question_comes_after_its_text_and_its_cards():
    b = _blocks([user("u1"), asst("a1", read("c1"), publish("p1"), text("Written up."), question("q1"))])[0]
    assert (_kinds(b["endingText"]), _kinds(b["cards"]), _kinds(b["endingTail"])) == (
        ["text"],
        ["artifacts"],
        ["question"],
    )


def test_a_publish_inside_the_fold_is_a_published_row():
    b = _blocks([user("u1"), asst("a1", read("c1"), publish("p1"), read("c2"))])[0]
    assert b["items"][1]["row"]["phrase"] == "Published"


def test_live_run_keeps_its_publishes_in_place_as_one_card():
    b = _blocks([user("u1"), asst("a1", read("c1"), publish("p1"), publish("p2"), read("c2"), streaming=True)])[0]
    assert _kinds(b["items"]) == ["step", "artifacts", "step"]
    assert [it["id"] for it in b["items"][1]["items"]] == ["art-p1", "art-p2"]
    assert b["cards"] == [] and b["endingText"] == [] and b["endingTail"] == []


def test_a_folded_run_shows_its_shown_screenshots_after_the_artifacts():
    b = _blocks([user("u1"), asst("a1", read("c1"), publish("p1"), screenshot("s1", show_user=True), text("done"))])[0]

    assert _kinds(b["cards"]) == ["artifacts", "screenshots"]
    assert b["cards"][1]["items"] == [STORED_SHOT]


def test_an_unflagged_screenshot_gets_no_card():
    b = _blocks([user("u1"), asst("a1", read("c1"), screenshot("s1"), text("done"))])[0]

    assert b["cards"] == []


def test_a_live_run_has_no_screenshot_card():
    b = _blocks([user("u1"), asst("a1", screenshot("s1", show_user=True), streaming=True)], in_flight=True)[0]

    assert "screenshots" not in _kinds(b["items"]) and b["cards"] == []


def test_a_flagged_screenshot_that_failed_gets_no_card():
    failed = screenshot("s1", show_user=True, media=(), status="error")
    b = _blocks([user("u1"), asst("a1", read("c1"), failed, text("done"))])[0]

    assert b["cards"] == []


def test_a_second_build_reuses_the_screenshot_card():
    expr = """(() => {
      const build = (previous) => buildRunBlocks(vars.turns, {latestArtifactsById: new Map(), mcpRows: [], previous});
      const first = build();
      const segs = vars.turns[1].segments;
      segs[2] = {...segs[2], content: `${segs[2].content} More.`};
      const second = build(first);
      return [first[0].cards[0].kind, second[0].cards[0] === first[0].cards[0], second[0] === first[0]];
    })()"""
    turns = [user("u1"), asst("a1", read("c1"), screenshot("s1", show_user=True), text("Here it is."))]

    assert run_transcript(expr, {"turns": turns}) == ["screenshots", True, False]


def test_checking_delegated_jobs_is_a_step_and_delegating_is_not():
    b = _blocks([user("u1"), asst("a1", read("c1"), check_jobs("j1"), delegate("d1"), read("c2"))], in_flight=True)[0]
    assert _kinds(b["items"]) == ["group", "delegated", "step"]
    assert b["items"][0]["line"]["text"] == "Read 1 file, checked delegated jobs"
    assert b["stats"]["steps"] == 3


def test_a_block_holds_the_merge_requests_its_own_run_published():
    entry = {"status": "opened", "merge_request_iid": 7}
    stamped = {**asst("a2", text("Done.")), "publish": [entry]}
    blocks = _blocks([user("u1"), asst("a1", read("c1")), stamped, user("u2"), asst("a3", text("Hi"))])
    assert [b["mergeRequests"] for b in blocks] == [[entry], []]
    assert [b["isLatest"] for b in blocks] == [False, True]


def test_only_a_publish_that_landed_with_a_merge_request_goes_in_the_card():
    opened = {"status": "opened", "merge_request_iid": 7}
    updated = {"status": "pushed", "merge_request_iid": 8}
    pushed = {"status": "pushed", "merge_request_iid": None}
    failed = {"status": "failed", "merge_request_iid": None}
    refused = {"status": "not_published", "merge_request_iid": None}
    turn = {**asst("a1", text("Done.")), "publish": [failed, opened, pushed, updated, refused]}
    (block,) = _blocks([user("u1"), turn])
    assert block["mergeRequests"] == [opened, updated]
    assert block["publishRows"] == [failed, pushed, refused]


@pytest.mark.parametrize("steps", [[], [read("c1")]], ids=["no-steps", "steps"])
@pytest.mark.parametrize("streaming", [True, False], ids=["live", "ended"])
def test_a_runs_question_goes_in_the_tail_below_its_publish_results(steps, streaming):
    turn = asst("a1", *steps, text("Done."), question("q1"), streaming=streaming)
    (block,) = _blocks([user("u1"), {**turn, "publish": [{"status": "opened", "merge_request_iid": 7}]}])
    assert _kinds(block["endingTail"]) == ["question"]
    assert "question" not in _kinds(block["items"])


def test_an_event_after_the_last_run_leaves_it_the_latest():
    event = {"id": "inbox-1", "role": "inbox_event", "kind": "ci_passed"}
    blocks = _blocks([user("u1"), asst("a1", text("Done.")), event])
    assert [b["isLatest"] for b in blocks] == [True, False]


def test_a_publish_list_survives_a_later_turn_that_joins_its_run():
    entry = {"status": "failed", "id": "run-status-r1"}
    carrier = {**asst("r1-publish"), "publish": [entry]}
    (block,) = _blocks([user("u1"), carrier, asst("r1-artifacts", publish("p1"))])
    assert block["publishRows"] == [entry]


def test_write_todos_and_blank_text_add_nothing_and_do_not_split_a_group():
    todos = tool_call("w1", "write_todos", {"todos": []}, result="ok")
    b = _blocks([user("u1"), asst("a1", read("c1"), todos, text("  "), read("c2"))], in_flight=True)[0]
    assert _kinds(b["items"]) == ["group"] and len(b["items"][0]["steps"]) == 2


def test_every_group_carries_its_line_and_thinking_adds_no_clause():
    b = _blocks([user("u1"), asst("a1", thinking(), read("c1"), bash("c2"))], in_flight=True)[0]
    line = b["items"][0]["line"]
    assert (line["text"], line["icon"], line["running"]) == ("Read 1 file, ran 1 command", "light-bulb", None)


@pytest.mark.parametrize(
    "segs,expected",
    [
        ([timed_thought("r1", 1200), timed_thought("r2", 3600)], "Thought for 5s"),
        ([timed_thought("r1", 1200), thinking()], "Thought"),
    ],
)
def test_a_group_of_only_thinking_reads_thought(segs, expected):
    assert _group_line(segs)["text"] == expected


def test_clauses_split_by_platform_and_mcp_server_and_only_the_first_is_capitalised():
    segs = [gitlab("g1"), gitlab("g2"), tool_call("m1", "sentry_find", {}, result="ok")]
    segs.append(tool_call("m2", "linear_list", {}, result="ok"))
    line = _group_line(segs, servers=["sentry", "linear"])
    assert line["text"] == "Called GitLab 2 times, used sentry, used linear"


def test_created_files_get_their_own_clause():
    write = tool_call("c1", "write_file", {"file_path": "/workspace/repo/n.py", "content": "a\n"}, result="ok")
    assert _group_line([write, edit("c2", "a\n", "b\n")])["text"] == "Created 1 file, edited 1 file"


def test_group_line_names_the_last_running_step():
    b = _blocks([user("u1"), asst("a1", read("c1"), bash("c2", status="running"), streaming=True)])[0]
    assert b["items"][0]["line"]["running"] == "Running pytest"


@pytest.mark.parametrize(
    "segs,expected",
    [
        ([subagent("t1", status="running"), subagent("t2", status="running")], "Running 2 subagents"),
        (
            [subagent("t1"), subagent("t2", status="running"), subagent("t3", status="running")],
            "Ran 1 subagent · running 2 subagents",
        ),
        ([subagent("t1"), subagent("t2", status="running")], "Ran 1 subagent · running 1 subagent"),
        ([read("c1"), bash("c2"), bash("c3", status="running")], "Read 1 file, ran 1 command · running pytest"),
        ([read("c1", result=None, status="running"), bash("c2")], "Reading x · ran 1 command"),
        ([gitlab("g1", status="running"), gitlab("g2", status="running")], "Calling GitLab"),
        ([subagent("t1"), subagent("t2")], "Ran 2 subagents"),
    ],
)
def test_running_steps_read_in_the_present_in_order_of_first_appearance(segs, expected):
    assert _group_line(segs)["text"] == expected


def test_a_second_build_reuses_rows_of_unchanged_segments():
    expr = """(() => {
      let calls = 0;
      const toolRow = window.toolRow;
      window.toolRow = (seg, ctx) => { calls++; return toolRow(seg, ctx); };
      const counts = [];
      const build = (names) => {
        const before = calls;
        const mcpRows = names.map((name) => ({ name, label: name, tool_prefix: `${name}_` }));
        buildRunBlocks(vars.turns, {inFlight: false, latestArtifactsById: new Map(), mcpRows});
        counts.push(calls - before);
      };
      build(["sentry"]);
      build(["sentry"]);
      vars.turns[1].segments[1].result = "error: gone";
      build(["sentry"]);
      build(["sentry", "linear"]);
      return counts;
    })()"""
    turns = [user("u1"), asst("a1", read("c1"), read("c2"), bash("c3"))]
    assert run_transcript(expr, {"turns": turns}) == [3, 0, 1, 3]


def test_a_second_build_reuses_artifacts_and_group_lines_of_unchanged_segments():
    expr = """(() => {
      let calls = 0;
      const artifactItem = window.artifactItem;
      window.artifactItem = (seg, latest) => { calls++; return artifactItem(seg, latest); };
      const latest = new Map();
      const build = () => buildRunBlocks(vars.turns, {inFlight: true, latestArtifactsById: latest, mcpRows: []});
      const first = build();
      const second = build();
      return [calls, first[0].items[0].line === second[0].items[0].line];
    })()"""
    turns = [user("u1"), asst("a1", read("c1"), read("c2"), publish("p1"), streaming=True)]
    assert run_transcript(expr, {"turns": turns}) == [1, True]


def test_a_text_segment_found_not_blank_is_not_read_again():
    expr = """(() => {
      let reads = 0;
      vars.turns[1].segments.push({ type: "text", get content() { reads++; return "Found it."; } });
      for (let i = 0; i < 3; i++) buildRunBlocks(vars.turns, {inFlight: true, mcpRows: []});
      return reads;
    })()"""
    assert run_transcript(expr, {"turns": [user("u1"), asst("a1", read("c1"))]}) == 1


def test_step_keys_survive_in_place_replay_mutation():
    expr = f"""(() => {{
      const keys = {KEYS};
      const before = keys({BUILD});
      const turn = vars.turns[1];
      turn.segments = turn.segments.filter((s) => s.type !== "thinking");
      turn.segments[0].result = "1  x";
      turn.segments[0].status = "done";
      return [before, keys({BUILD})];
    }})()"""
    live = {"type": "thinking", "id": "r1", "content": "", "status": "running", "startedAt": 1, "endedAt": None}
    turns = [user("u1"), asst("a1", live, read("c1", result=None, status="running"), read("c2"), streaming=True)]
    before, after = run_transcript(expr, {"turns": turns, "inFlight": True, "servers": []})
    assert {"s-c1", "s-c2"} <= set(before) & set(after)


def test_duplicate_segment_ids_still_get_unique_keys():
    keys = _keys([user("u1"), asst("a1", timed_thought("r1", 10), timed_thought("r1", 10), read("c1"))])
    assert len(keys) == len(set(keys))


def test_run_status_attaches_to_the_preceding_block_and_does_not_end_it():
    blocks = _blocks([user("u1"), asst("a1", read("c1")), status_turn("aborted"), user("u2"), asst("a2", text("ok"))])
    assert [len(b["statuses"]) for b in blocks] == [1, 0]
    assert blocks[0]["endedAt"] == ENDED and blocks[0]["lastTurn"]["id"] == "a1"


def test_a_silent_marker_under_an_answer_shows_nothing():
    marker = {**status_turn("aborted"), "run_id": "run-u1", "silent": True}
    blocks = _blocks([user("u1"), asst("a1", text("ok")), marker])
    assert [len(b["statuses"]) for b in blocks] == [0]


@pytest.mark.parametrize(
    ("turns", "statuses"),
    [
        ([user("u1"), {**status_turn("aborted"), "run_id": "run-u1", "silent": True}], [1]),
        ([user("u1"), asst("a1", streaming=True), {**status_turn("aborted"), "silent": True}], [1]),
        ([user("u1"), asst("a1", text("ok")), {**status_turn("aborted"), "run_id": "run-9", "silent": True}], [0, 1]),
    ],
    ids=["reloaded", "live", "a-run-without-a-prompt"],
)
def test_a_silent_marker_of_a_stop_that_left_no_answer_is_drawn(turns, statuses):
    assert [len(b["statuses"]) for b in _blocks(turns)] == statuses


def test_a_marker_carrying_its_own_run_id_is_its_own_block():
    marker = {**status_turn("failed"), "run_id": "run-9"}
    blocks = _blocks([user("u1"), asst("a1", text("ok")), marker])
    assert [len(b["statuses"]) for b in blocks] == [0, 1]
    assert blocks[1]["runId"] == "run-9"


def test_a_turn_carrying_a_new_run_id_starts_a_block_without_an_anchor():
    artifacts = {**asst("x1", publish("p1")), "run_id": "run-9"}
    blocks = _blocks([user("u1"), asst("a1", text("ok")), artifacts])
    assert [b["anchor"] and b["anchor"]["id"] for b in blocks] == ["u1", None]
    assert blocks[1]["runId"] == "run-9" and blocks[0]["key"] == "u1"


def test_a_stamped_turn_after_an_anchor_without_a_run_id_stays_in_its_block():
    anchor = {k: v for k, v in user("u1").items() if k != "run_id"}
    blocks = _blocks([anchor, {**asst("a1", read("c1")), "run_id": "run-u1"}])
    assert [(b["key"], b["anchor"] and b["anchor"]["id"], b["stats"]["steps"]) for b in blocks] == [("u1", "u1", 1)]


def test_while_in_flight_the_last_block_is_live_even_when_it_is_a_pending_prompt():
    blocks = _blocks([user("u1"), asst("a1", read("c1")), user("u2", pending=True)], in_flight=True)
    assert [b["live"] for b in blocks] == [False, True] and blocks[0]["folded"] is True


def test_block_key_is_the_anchor_id_with_or_without_its_run_id():
    turns = [user("u1"), asst("a1", read("c1"))]
    streamed = [{k: v for k, v in turns[0].items() if k != "run_id"}, turns[1]]
    assert _blocks(turns)[0]["key"] == _blocks(streamed)[0]["key"] == "u1"


def test_question_item_carries_its_turn_index():
    b = _blocks([user("u1"), asst("a1", read("c1")), asst("a2", question("q1"))])[0]
    assert b["endingTail"][0]["turnIndex"] == 2


def test_a_block_carries_its_last_turn():
    turns = [user("u1"), asst("a1", read("c1")), asst("a2", text("ok")), user("u2"), asst("a3", text("hi"))]
    assert [b["lastTurn"]["id"] for b in _blocks(turns)] == ["a2", "a3"]


def test_the_copy_turn_is_the_last_with_text_even_when_a_turn_that_only_publishes_follows():
    b = _blocks([user("u1"), asst("a1", bash("c1"), text("Final answer")), asst("a2", publish("p1"))])[0]
    assert (b["lastTurn"]["id"], b["copyTurn"]["id"]) == ("a2", "a1")


@pytest.mark.parametrize(
    "ending",
    [[asst("a2", question("q1"))], [asst("a2", read("c2"))], [status_turn("failed")], [status_turn("aborted")], []],
    ids=["question", "step", "failed", "stopped", "no-marker"],
)
def test_a_run_offers_no_copy_of_an_update_folded_with_its_steps(ending):
    b = _blocks([user("u1"), asst("a1", text("I'll run the tests first."), bash("c1")), *ending])[0]
    assert b["folded"]
    assert b["copyTurn"] is None


@pytest.mark.parametrize(
    "turns",
    [
        [asst("a1", bash("c1"), text("Both engines work."), question("q1"))],
        [asst("a1", bash("c1"), text("Half of it is done.")), status_turn("aborted")],
        [asst("a1", text("The answer so far")), status_turn("aborted")],
    ],
    ids=["beside-a-question", "after-the-last-step", "in-a-run-without-steps"],
)
def test_a_run_offers_a_copy_of_the_text_it_shows(turns):
    b = _blocks([user("u1"), *turns])[0]
    assert b["copyTurn"]["id"] == "a1"


def test_a_streaming_run_offers_no_copy_turn():
    b = _blocks([user("u1"), asst("a1", text("Partial")), asst("a2", read("c1"), streaming=True)])[0]
    assert b["copyTurn"] is None


def test_a_question_the_agent_could_not_ask_carries_a_failed_row():
    item = _blocks([user("u1"), asst("a1", refused_question("q1"))])[0]["items"][0]
    assert item["kind"] == "question" and item["row"]["failed"] is True


REBUILD = """(() => {
  const build = (previous) =>
    buildRunBlocks(vars.turns, {latestArtifactsById: new Map(), mcpRows: [], previous});
  const first = build();
  const again = build(first);
  vars.turns[3].segments[0].content += " more";
  const streamed = build(again);
  Object.assign(vars.turns[3].segments[1], {result: "1  x", status: "done"});
  const landed = build(streamed);
  return {
    again: again === first,
    streamed: streamed === first,
    finished: landed[0] === first[0],
    finishedItems: landed[0].items.every((item, i) => item === first[0].items[i]),
    liveText: landed[1].items[0] === first[1].items[0],
    liveStep: landed[1].items[1] === first[1].items[1],
  };
})()"""


def test_a_changed_group_keeps_the_objects_of_its_unchanged_steps():
    expr = """(() => {
      const build = (previous) => buildRunBlocks(vars.turns, {inFlight: true, mcpRows: [], previous});
      const first = build();
      vars.turns[1].segments[1].args = '{"file_path": "/workspace/repo/b.py"}';
      const next = build(first);
      const [before, after] = [first[0].items[0], next[0].items[0]];
      return [after === before, after.steps.map((step, i) => step === before.steps[i])];
    })()"""
    turns = [user("u1"), asst("a1", read("c1"), read("c2", result=None, status="running"), streaming=True)]
    assert run_transcript(expr, {"turns": turns}) == [False, [True, False]]


def test_a_rebuild_keeps_every_block_and_item_that_did_not_change():
    turns = [
        user("u1"),
        asst("a1", read("c1"), read("c2"), text("Done.")),
        user("u2"),
        asst("a2", text("Looking"), read("c3", result=None, status="running"), streaming=True),
    ]
    assert run_transcript(REBUILD, {"turns": turns}) == {
        "again": True,
        "streamed": True,
        "finished": True,
        "finishedItems": True,
        "liveText": True,
        "liveStep": False,
    }


def test_a_changed_mcp_server_icon_or_read_only_list_re_derives_its_rows():
    expr = """(() => {
      let calls = 0;
      const toolRow = window.toolRow;
      window.toolRow = (seg, ctx) => { calls++; return toolRow(seg, ctx); };
      const seen = [];
      const build = (icon, readOnly) => {
        const before = calls;
        const mcpRows = [{ name: "sentry", label: "sentry", tool_prefix: "sentry_", icon, read_only_tools: readOnly }];
        const opts = { inFlight: false, latestArtifactsById: new Map(), mcpRows };
        const blocks = buildRunBlocks(vars.turns, opts);
        seen.push([calls - before, blocks[0].items[0].row.iconSrc]);
      };
      build("", []);
      build("", []);
      build("https://x.test/a.png", []);
      build("https://x.test/a.png", ["search_issues"]);
      build("https://x.test/a.png", ["search_issues"]);
      return seen;
    })()"""
    turns = [user("u1"), asst("a1", tool_call("c1", "sentry_search_issues", {"query": "x"}, result="[]"))]
    assert run_transcript(expr, {"turns": turns}) == [
        [1, ""],
        [0, ""],
        [1, "https://x.test/a.png"],
        [1, "https://x.test/a.png"],
        [0, "https://x.test/a.png"],
    ]


def _inbox_event(event_id, kind="ci_passed"):
    return {"id": event_id, "role": "inbox_event", "kind": kind, "summary": "CI on !9: pipeline 1 passed"}


def test_a_remembered_event_is_a_compact_block_of_its_own_between_runs():
    turns = [user("u1"), asst("a1", text("Done.")), _inbox_event("inbox-e1"), user("u2"), asst("a2", text("Again."))]

    blocks = _blocks(turns)

    assert [block["key"] for block in blocks] == ["u1", "inbox-e1", "u2"]
    event_block = blocks[1]
    assert event_block["event"]["kind"] == "ci_passed"
    assert (event_block["anchor"], event_block["items"]) == (None, [])
    assert [block["event"] for block in (blocks[0], blocks[2])] == [None, None]


def test_an_event_after_the_live_run_leaves_that_run_live():
    turns = [user("u1"), asst("a1", read("c1", result=None, status="running")), _inbox_event("inbox-e1")]

    blocks = _blocks(turns, in_flight=True)

    assert [block["live"] for block in blocks] == [True, False]


def _cards(block):
    return block["cards"]


def _items(block):
    return block["items"]


def test_enriched_legs_win_over_the_tool_result():
    seg = delegate(legs=[enriched_leg(state="finished")])
    item = _cards(_blocks([user("u1"), asst("a1", read("c1"), seg, text("done"))])[0])[0]
    assert item["kind"] == "delegated" and item["legs"][0]["state"] == "finished" and item["goal"] == "Fix lint"


def test_streaming_card_falls_back_to_the_tool_result():
    failed = {"repo_id": "a/y", "ref": "", "error": "no access", "still_runs": False}
    lost = {"repo_id": "a/z", "ref": "", "error": "late", "still_runs": True}
    result = {
        "batch_id": "b",
        "started": [started_leg(), started_leg("a/w", after_turn=True)],
        "failed": [failed, lost],
    }
    item = _items(_blocks([user("u1"), asst("a1", delegate(result=result), streaming=True)], in_flight=True)[0])[0]
    assert [leg["state"] for leg in item["legs"]] == ["queued", "waits", "failed", "lost"]
    assert item["legs"][2]["error"] == "no access" and item["legs"][0]["merge_request_url"] == ""
    assert item["legs"][0]["session_url"] == "https://daiv.example/dashboard/sessions/t-a-x/"
    assert all(set(leg) == set(item["legs"][0]) for leg in item["legs"])


def test_a_leg_keeps_only_web_or_page_links():
    lost = {"repo_id": "a/z", "ref": "", "error": "late", "still_runs": True, "session_url": "javascript:alert(1)"}
    result = {"batch_id": "b", "started": [], "failed": [lost]}
    mr = "https://git.example/a/y/-/merge_requests/2"
    legs = [
        enriched_leg(merge_request_url="javascript:alert(1)//merge_requests/1", session_url="/sessions/t-a-x/"),
        enriched_leg("a/y", "", state="finished", merge_request_url=mr),
    ]
    seg = delegate(result=result, legs=legs)
    shown = _cards(_blocks([user("u1"), asst("a1", read("c1"), seg, text("done"))])[0])[0]["legs"]
    assert [(leg["repo_id"], leg["merge_request_url"], leg["session_url"]) for leg in shown] == [
        ("a/x", "", "/sessions/t-a-x/"),
        ("a/y", mr, ""),
        ("a/z", "", ""),
    ]


def test_a_refused_follow_up_is_a_row_of_its_own_and_a_followed_up_leg_keeps_its_mark():
    refused = {"repo_id": "a/x", "ref": "", "error": "Still working.", "still_runs": False, "thread_id": "t-a-x"}
    result = {"batch_id": "b", "started": [started_leg("a/y")], "failed": [refused]}
    legs = [enriched_leg("a/x", "", state="failed"), enriched_leg("a/y", "", state="running", leg_follow_up=True)]
    seg = delegate(result=result, legs=legs)
    shown = _cards(_blocks([user("u1"), asst("a1", read("c1"), seg, text("done"))])[0])[0]["legs"]
    assert [(leg["repo_id"], leg["state"], leg["error"], leg["leg_follow_up"]) for leg in shown] == [
        ("a/x", "failed", "", False),
        ("a/y", "running", "", True),
        ("a/x", "failed", "Still working.", True),
    ]
    assert shown[2]["thread_id"] == "t-a-x"


def test_a_started_leg_links_to_the_pages_own_session_path():
    turns = [user("u1"), asst("a1", delegate(), streaming=True)]
    labels = {"session_path": "/dashboard/sessions/{thread_id}/"}
    item = _items(_blocks(turns, in_flight=True, labels=labels)[0])[0]
    assert item["legs"][0]["session_url"] == "/dashboard/sessions/t-a-x/"


def test_whole_call_failure_is_the_card_error():
    seg = delegate(result={"error": "nope"})
    item = _items(_blocks([user("u1"), asst("a1", seg, streaming=True)], in_flight=True)[0])[0]
    assert item["error"] == "nope" and item["legs"] == []


def test_a_null_batch_with_nothing_started_is_the_card_error():
    failed = {"repo_id": "a/y", "ref": "main", "error": "no access", "still_runs": False}
    seg = delegate(result={"batch_id": None, "started": [], "failed": [failed]}, legs=[enriched_leg()])
    item = _items(_blocks([user("u1"), asst("a1", seg, streaming=True)], in_flight=True)[0])[0]
    assert item["error"] == "a/y \u00b7 main: no access" and item["legs"] == []
    empty = delegate(result={"batch_id": None, "started": [], "failed": []})
    item = _items(_blocks([user("u1"), asst("a1", empty, streaming=True)], in_flight=True)[0])[0]
    assert item["error"] == "No job started."


def test_a_running_call_has_no_error_and_no_legs():
    item = _items(_blocks([user("u1"), asst("a1", delegate(result="null"), streaming=True)], in_flight=True)[0])[0]
    assert item["error"] == "" and item["legs"] == []
    running = {**delegate(), "result": None, "status": "running"}
    item = _items(_blocks([user("u1"), asst("a1", running, streaming=True)], in_flight=True)[0])[0]
    assert item["error"] == "" and item["legs"] == []


def test_a_call_the_run_never_answered_is_the_card_error():
    unanswered = {**delegate(), "result": None, "status": "error"}
    item = _cards(_blocks([user("u1"), asst("a1", read("c1"), unanswered, text("done"))])[0])[0]
    assert item["error"] == "The call didn't finish." and item["legs"] == [] and item["goal"] == "Fix lint"


def test_a_non_json_result_is_the_card_error():
    seg = delegate(result="the service is down")
    item = _items(_blocks([user("u1"), asst("a1", seg, streaming=True)], in_flight=True)[0])[0]
    assert item["error"] == "the service is down" and item["legs"] == []


def test_a_refused_target_joins_the_enriched_legs_with_its_error():
    refused = {"repo_id": "a/y", "ref": "", "error": "no access", "still_runs": False}
    result = {"batch_id": "b", "started": [started_leg()], "failed": [refused]}
    seg = delegate(result=result, legs=[enriched_leg(state="running"), enriched_leg("a/y", "", state="failed")])
    legs = _cards(_blocks([user("u1"), asst("a1", read("c1"), seg, text("done"))])[0])[0]["legs"]
    assert [(leg["repo_id"], leg["state"], leg["error"]) for leg in legs] == [
        ("a/x", "running", ""),
        ("a/y", "failed", "no access"),
    ]
    only = delegate(result=result, legs=[enriched_leg(state="running")])
    legs = _cards(_blocks([user("u1"), asst("a1", read("c1"), only, text("done"))])[0])[0]["legs"]
    assert [(leg["repo_id"], leg["state"], leg["error"]) for leg in legs] == [
        ("a/x", "running", ""),
        ("a/y", "failed", "no access"),
    ]


@pytest.mark.parametrize(("state", "shown"), [("running", ("running", "")), ("lost", ("lost", "late"))])
def test_a_leg_that_still_runs_is_its_enriched_leg_whatever_state_it_moved_on_to(state, shown):
    lost = {"repo_id": "a/z", "ref": "", "error": "late", "still_runs": True}
    result = {"batch_id": "b", "started": [started_leg()], "failed": [lost]}
    seg = delegate(result=result, legs=[enriched_leg(state="running"), enriched_leg("a/z", "", state=state)])
    legs = _cards(_blocks([user("u1"), asst("a1", read("c1"), seg, text("done"))])[0])[0]["legs"]
    assert [(leg["repo_id"], leg["state"], leg["error"]) for leg in legs] == [("a/x", "running", ""), ("a/z", *shown)]


def test_delegate_is_not_a_step_and_is_hoisted_before_artifacts():
    b = _blocks([user("u1"), asst("a1", read("c1"), delegate(), publish("p1"), read("c2"), text("x"))])[0]
    assert b["stats"]["steps"] == 2 and _kinds(b["cards"]) == ["delegated", "artifacts"]
    assert _kinds(b["items"]) == ["step", "special", "special", "step"]


def test_a_folded_run_ends_with_its_text_then_its_cards_then_its_question():
    b = _blocks([user("u1"), asst("a1", read("c1"), delegate(), publish("p1"), text("Done."), question("q1"))])[0]
    assert (_kinds(b["endingText"]), _kinds(b["cards"]), _kinds(b["endingTail"])) == (
        ["text"],
        ["delegated", "artifacts"],
        ["question"],
    )


def test_each_delegate_call_of_a_folded_run_is_its_own_card_with_its_own_legs():
    first = delegate("d1", legs=[enriched_leg("a/x")])
    second = delegate("d2", legs=[enriched_leg("a/y", state="finished")])
    b = _blocks([user("u1"), asst("a1", read("c1"), first, read("c2"), second, text("x"))])[0]
    assert [c["seg"]["id"] for c in b["cards"]] == ["d1", "d2"]
    assert [c["legs"][0]["repo_id"] for c in b["cards"]] == ["a/x", "a/y"]
    assert b["stats"]["steps"] == 2


def test_a_live_delegated_item_is_identical_across_derives_until_its_segment_changes():
    turns = [user("u1"), asst("a1", read("c1"), delegate("d1"), streaming=True)]
    expr = """(() => {
  const a = buildRunBlocks(vars.turns, {inFlight: true});
  const b = buildRunBlocks(vars.turns, {inFlight: true, previous: a});
  return [a[0].items[1] === b[0].items[1], a[0] === b[0]];
})()"""
    assert run_transcript(expr, {"turns": turns}) == [True, True]


def test_the_folded_row_of_a_delegate_call_counts_its_started_jobs():
    result = {"batch_id": "b", "started": [started_leg(), started_leg("a/y")], "failed": []}
    b = _blocks([user("u1"), asst("a1", read("c1"), delegate(result=result), read("c2"))])[0]
    assert b["items"][1]["row"]["phrase"] == "Delegated 2 jobs"
    one = _blocks([user("u1"), asst("a1", read("c1"), delegate(), read("c2"))])[0]
    assert one["items"][1]["row"]["phrase"] == "Delegated 1 job"
    none = _blocks([user("u1"), asst("a1", read("c1"), delegate(result="null"), read("c2"))])[0]
    assert none["items"][1]["row"]["phrase"] == "Delegated jobs"


def test_cancelling_delegated_jobs_has_its_own_group_line():
    cancel = tool_call("j2", "cancel_delegated_jobs", {"batch_id": "b1"}, result='{"cancelled": []}')
    assert _group_line([check_jobs("j1"), cancel])["text"] == "Checked delegated jobs, cancelled delegated jobs"
    assert _group_line([cancel, cancel])["text"] == "Cancelled delegated jobs 2 times"


def _setup(listing, *, turns=None, in_flight=False):
    prompt = {**user("u1"), "setup": listing}
    return _blocks([prompt, *(turns if turns is not None else [asst("a1", text("Hi."))])], in_flight=in_flight)[0]


@pytest.mark.parametrize(
    ("step", "label", "detail"),
    [
        (setup_step("wake"), "Wake the sandbox", ""),
        (setup_step("wake", "skipped", reason="gone"), "Wake the sandbox", "no longer there"),
        (setup_step("wake", "skipped", reason="env_changed"), "Wake the sandbox", "environment changed"),
        (
            setup_step("wake", "skipped", reason="plugin_gone"),
            "Wake the sandbox",
            "a plugin was turned off or belongs to someone else",
        ),
        (setup_step("wake", "skipped", reason="egress_failed"), "Wake the sandbox", "couldn't be reused"),
        (setup_step("wake", "skipped", reason="something_new"), "Wake the sandbox", "couldn't be reused"),
        (setup_step("clone", repos=["shop"], ref="main"), "Clone shop", "main"),
        (setup_step("clone", repos=["shop", "api"], ref="main"), "Clone 2 repositories", "shop, api"),
        (setup_step("connect", count=1), "Connect 1 MCP server", ""),
        (
            setup_step("connect", "gap", count=3, missing=["sentry", "jira"]),
            "Connect 3 MCP servers",
            "couldn't connect to sentry, jira",
        ),
        (setup_step("start", env="Python 3.14"), "Start the sandbox", "Python 3.14"),
        (setup_step("start", "gap", env="Python 3.14"), "Start the sandbox", "without Docker"),
        (setup_step("copy"), "Copy the code in", ""),
        (setup_step("update", ref="main", result="advanced"), "Update main", ""),
        (setup_step("update", ref="main", result="diverged"), "Update main", "kept unpublished changes"),
        (setup_step("update", "gap", ref="main", result="unreachable"), "Update main", "kept the sandbox's copy"),
        (setup_step("hooks", "gap", missing=["acme", "tdd"]), "Run the plugins' hooks", "hooks are off for acme, tdd"),
    ],
)
def test_a_setup_step_says_what_it_did(step, label, detail):
    (shown,) = _setup(setup_listing(step))["setup"]["steps"]
    assert (shown["label"], shown["detail"]) == (label, detail)


@pytest.mark.parametrize(
    ("step", "name", "time"),
    [
        (setup_step("copy", "pending"), "to come", ""),
        (setup_step("copy", took=300), "done", "1s"),
        (setup_step("copy", took=65_000), "done", "1m 5s"),
        (setup_step("update", "gap", ref="main", result="unreachable"), "done with a gap", "2s"),
        (setup_step("wake", "skipped", reason="gone"), "not needed", ""),
        (setup_step("hooks", "gap", started_at=None, ended_at=None, missing=["acme"]), "done with a gap", ""),
        (setup_step("copy", "failed"), "failed", "2s"),
        (setup_step("copy", "stopped"), "stopped", "2s"),
    ],
)
def test_a_setup_step_names_its_state_and_how_long_it_took(step, name, time):
    (shown,) = _setup(setup_listing(step))["setup"]["steps"]
    assert (shown["stateName"], shown["time"]) == (name, time)


@pytest.mark.parametrize(
    ("listing", "label", "gap", "spoken"),
    [
        (setup_listing(setup_step("copy")), "Ready in 9s", "", "Ready in 9 seconds"),
        (setup_listing(setup_step("copy"), took=70_000), "Ready in 1m 10s", "", "Ready in 1m 10s"),
        (
            setup_listing(setup_step("connect", "gap", count=3, missing=["sentry"])),
            "Ready in 9s",
            "without sentry",
            "Ready in 9 seconds, without sentry",
        ),
        (
            setup_listing(
                setup_step("connect", "gap", count=3, missing=["sentry", "jira"]),
                setup_step("update", "gap", ref="main", result="unreachable"),
            ),
            "Ready in 9s",
            "without 2 MCP servers · main not updated",
            "Ready in 9 seconds, without 2 MCP servers · main not updated",
        ),
        (
            setup_listing(setup_step("start", "gap", env="Python 3.14")),
            "Ready in 9s",
            "without Docker",
            "Ready in 9 seconds, without Docker",
        ),
        (
            setup_listing(setup_step("hooks", "gap", missing=["acme"])),
            "Ready in 9s",
            "without acme’s hooks",
            "Ready in 9 seconds, without acme’s hooks",
        ),
        (
            setup_listing(setup_step("hooks", "gap", missing=["acme", "tdd"])),
            "Ready in 9s",
            "without the hooks of 2 plugins",
            "Ready in 9 seconds, without the hooks of 2 plugins",
        ),
        (
            setup_listing(setup_step("start", "failed", env=""), outcome="failed"),
            "Couldn't get ready",
            "",
            "Couldn't get ready: Start the sandbox",
        ),
        (setup_listing(outcome="failed"), "Couldn't get ready", "", "Couldn't get ready"),
        (
            setup_listing(setup_step("start", "stopped", env=""), outcome="stopped"),
            "Stopped while getting ready",
            "",
            "Stopped while getting ready",
        ),
    ],
)
def test_the_setup_line_says_how_getting_ready_went(listing, label, gap, spoken):
    shown = _setup(listing)["setup"]
    assert (shown["label"], shown["gap"], shown["spoken"]) == (label, gap, spoken)


def test_setup_steps_are_not_counted_as_the_runs_steps():
    listing = setup_listing(setup_step("clone", repos=["shop"], ref="main"), setup_step("copy"))
    b = _setup(listing, turns=[asst("a1", read("c1"), text("Hi."))])
    assert b["folded"] and b["stats"]["steps"] == 1 and len(b["setup"]["steps"]) == 2


def test_a_failed_runs_marker_can_hold_its_setup():
    marker = {**status_turn("failed"), "setup": setup_listing(setup_step("copy", "failed"), outcome="failed")}
    (b,) = _blocks([marker])
    assert b["setup"]["label"] == "Couldn't get ready"


@pytest.mark.parametrize("outcome", ["ready", "failed"])
def test_a_run_without_a_prompt_gets_ready_under_a_line_of_its_own(outcome):
    before = {**user("u1"), "setup": setup_listing(setup_step("copy"), outcome=outcome)}
    opening = {**asst("run-r2", received_at=None), "run_id": "r2"}
    live = {**asst("a2", streaming=True), "setup": setup_listing(setup_step("wake", "running"), outcome=None)}

    first, second = _blocks([before, asst("a1", text("Hi.")), opening, live], in_flight=True)

    assert (first["setup"]["outcome"], first["preparing"]) == (outcome, False)
    assert (second["preparing"], [step["id"] for step in second["setup"]["steps"]]) == (True, ["wake"])


def test_a_replayed_list_does_not_reopen_the_one_the_server_ended():
    replayed = {**asst("a1", streaming=True), "setup": setup_listing(setup_step("copy", "running"), outcome=None)}
    b = _setup(setup_listing(setup_step("copy")), turns=[replayed], in_flight=True)
    assert (b["preparing"], b["setup"]["label"]) == (False, "Ready in 9s")


@pytest.mark.parametrize(
    ("turn", "preparing", "shown"),
    [
        (asst("a1", streaming=True), True, True),
        ({**asst("a1", streaming=True), "ready": True}, False, False),
        (asst("a1", text("Hi."), streaming=True), False, False),
        (asst("a1"), False, False),
    ],
)
def test_a_list_that_never_ended_shows_only_until_its_run_gets_past_it(turn, preparing, shown):
    listing = setup_listing(setup_step("copy", "running", took=None), outcome=None)
    b = _setup(listing, turns=[turn], in_flight=True)
    assert (b["preparing"], b["setup"] is not None) == (preparing, shown)


def test_a_run_without_setup_steps_shows_no_line():
    b = _blocks([user("u1"), asst("a1", text("Hi."))])[0]
    assert (b["preparing"], b["setup"]) == (False, None)
