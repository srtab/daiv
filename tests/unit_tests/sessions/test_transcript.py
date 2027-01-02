from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from types import MethodType, SimpleNamespace

from django.contrib.sites.models import Site
from django.urls import reverse
from django.utils import timezone

import pytest
from langchain_core.messages import AIMessage
from sessions.artifacts import serialize_artifact
from sessions.delegation import Delegations
from sessions.executor.lock import LiveRun, SessionActivity
from sessions.inbox.merge_request_jobs import NOT_STARTED_CLOSED, NOT_STARTED_MERGED
from sessions.legs import NOT_RUN_CLOSED, NOT_RUN_MERGED
from sessions.models import CHAT_PROMPT_MAX_LENGTH, Run, RunArtifact, RunStatus, Session, SessionOrigin
from sessions.transcript import (
    RETRY_MESSAGE,
    annotate_transcript,
    expired_run_turns,
    mark_delegations,
    mark_skill_links,
    marker_id,
    retry_message,
)
from sessions.turns import build_turns, tool_call_segment
from skills.models import Skill, SkillInvocation, SkillScope

from core.constants import (
    CANCELLED_BY_COORDINATOR_MESSAGE,
    CANCELLED_BY_USER_MESSAGE,
    INTERRUPTED_MESSAGE,
    RUN_FAILED_MESSAGE,
)
from core.provider_failures import failure_message
from tests.unit_tests import translation_stub
from tests.unit_tests.chat.transcript_fixtures import setup_listing
from tests.unit_tests.plugins.helpers import install, plugin_json, use
from tests.unit_tests.plugins.helpers import skill as skill_md
from tests.unit_tests.sessions.conftest import (
    delegate_segment,
    delegate_turns,
    make_artifact,
    make_coordinator,
    make_leg,
)

LIVE_ENTRY_KEYS = (
    "status",
    "repository",
    "sibling",
    "merge_request_iid",
    "merge_request_web_url",
    "merge_request_title",
    "lines_added",
    "lines_removed",
    "error",
)

CREATED_AT = datetime(2026, 7, 31, 12, 0, 0, tzinfo=UTC)
STARTED_AT = datetime(2026, 7, 31, 12, 0, 2, tzinfo=UTC)
FINISHED_AT = datetime(2026, 7, 31, 12, 5, 0, tzinfo=UTC)


def _run(
    rid,
    *,
    status=RunStatus.SUCCESSFUL,
    message_id="",
    error_message="",
    prompt="",
    trigger_type=SessionOrigin.CHAT,
    created_at=None,
    started_at=None,
    finished_at=None,
    is_cancelled=False,
    is_interrupted=False,
    publish_status="",
    publish_error="",
    pushed_sha="",
    files_changed=None,
    lines_added=None,
    lines_removed=None,
    merge_request_iid=None,
    merge_request_web_url="",
    code_changes=False,
    repo_id="srtab/daiv",
    merge_request_title="",
    repo_publishes=(),
    failure_kind="",
    failure_provider="",
    runs_alone=False,
    setup=None,
):
    run = SimpleNamespace(
        id=rid,
        status=status,
        message_id=message_id,
        error_message=error_message,
        prompt=prompt,
        trigger_type=trigger_type,
        created_at=created_at,
        started_at=started_at,
        finished_at=finished_at,
        is_cancelled=is_cancelled,
        is_interrupted=is_interrupted,
        publish_status=publish_status,
        publish_error=publish_error,
        pushed_sha=pushed_sha,
        files_changed=files_changed,
        lines_added=lines_added,
        lines_removed=lines_removed,
        merge_request_iid=merge_request_iid,
        merge_request_web_url=merge_request_web_url,
        code_changes=code_changes,
        repo_id=repo_id,
        merge_request_title=merge_request_title,
        repo_publishes=list(repo_publishes),
        failure_kind=failure_kind,
        failure_provider=failure_provider,
        runs_alone=runs_alone,
        setup=setup,
    )
    run.main_publish = MethodType(Run.main_publish, run)
    return run


def _holding(holder):
    return SessionActivity(
        in_flight=True,
        holder=holder,
        live=LiveRun(id="holder-1", record_id="holder-1", stoppable=False, started_at=CREATED_AT),
    )


def _user(tid, text="hi"):
    return {"id": tid, "role": "user", "segments": [{"type": "text", "content": text}]}


def _assistant(tid, text="ok"):
    return {"id": tid, "role": "assistant", "segments": [{"type": "text", "content": text}]}


def test_successful_runs_add_no_markers():
    turns = [_user("h1"), _assistant("a1")]
    runs = [_run("r1", message_id="h1")]
    assert annotate_transcript(turns, runs) == turns


def test_failed_middle_run_inserts_marker_after_its_segment_by_message_id():
    turns = [_user("h1"), _assistant("a1"), _user("h2"), _assistant("a2")]
    runs = [
        _run(
            "r1", message_id="h1", status=RunStatus.FAILED, error_message="Run failed. Check server logs for details."
        ),
        _run("r2", message_id="h2"),
    ]
    result = annotate_transcript(turns, runs)
    assert [t["id"] for t in result] == ["h1", "a1", "run-status-r1", "h2", "a2"]
    marker = result[2]
    assert marker["role"] == "run_status"
    assert marker["status"] == "failed"
    assert marker["message"] == "Run failed. Check server logs for details."


def test_a_run_its_owner_stopped_keeps_a_silent_marker():
    turns = [_user("h1"), _assistant("a1")]
    runs = [_run("r1", message_id="h1", status=RunStatus.FAILED, error_message=CANCELLED_BY_USER_MESSAGE)]
    result = annotate_transcript(turns, runs)
    assert result[-1] == {
        "id": "run-status-r1",
        "role": "run_status",
        "status": "aborted",
        "message": CANCELLED_BY_USER_MESSAGE,
        "silent": True,
    }


def test_ordinal_fallback_when_message_id_missing():
    turns = [_user("h1"), _assistant("a1"), _user("h2"), _assistant("a2")]
    runs = [
        _run("r1"),  # background/legacy, no message_id -> ordinal (1st user turn)
        _run("r2", status=RunStatus.FAILED, error_message="boom"),  # ordinal (2nd user turn)
    ]
    result = annotate_transcript(turns, runs)
    assert [t["id"] for t in result] == ["h1", "a1", "h2", "a2", "run-status-r2"]


def test_pre_checkpoint_failure_synthesizes_user_turn_and_marker():
    # Run failed before its human message reached the checkpoint: message_id set but absent from turns.
    turns = [_user("h1"), _assistant("a1")]
    runs = [
        _run("r1", message_id="h1"),
        _run("r2", message_id="h2-missing", status=RunStatus.FAILED, error_message="boom", prompt="please fix X"),
    ]
    result = annotate_transcript(turns, runs)
    assert [t["id"] for t in result] == ["h1", "a1", "run-r2", "run-status-r2"]
    assert result[2] == {
        "id": "run-r2",
        "role": "user",
        "segments": [{"type": "text", "content": "please fix X"}],
        "rebuilt": True,
        "run_id": "r2",
    }


def test_multiple_failed_middle_runs_each_get_a_marker():
    turns = [_user("h1"), _assistant("a1"), _user("h2"), _assistant("a2"), _user("h3"), _assistant("a3")]
    runs = [
        _run("r1", message_id="h1", status=RunStatus.FAILED, error_message="e1"),
        _run("r2", message_id="h2", status=RunStatus.FAILED, error_message="e2"),
        _run("r3", message_id="h3"),
    ]
    result = annotate_transcript(turns, runs)
    assert [t["id"] for t in result] == ["h1", "a1", "run-status-r1", "h2", "a2", "run-status-r2", "h3", "a3"]


def test_expired_session_with_only_successful_runs_yields_no_turns():
    # No checkpoint (turns empty), old successful runs -> nothing to render (expired banner handles it).
    assert annotate_transcript([], [_run("r1", message_id="h1")]) == []


def test_non_chat_failed_run_shows_generic_message_not_raw_error():
    turns = [_user("h1"), _assistant("a1")]
    raw = "enqueue_failed: GitCommandError: clone failed\nTraceback (most recent call last): ..."
    runs = [_run("r1", trigger_type=SessionOrigin.SCHEDULE, status=RunStatus.FAILED, error_message=raw)]
    result = annotate_transcript(turns, runs)
    marker = result[-1]
    assert marker["role"] == "run_status"
    assert marker["status"] == "failed"
    assert marker["message"] == RUN_FAILED_MESSAGE
    assert "GitCommandError" not in marker["message"]
    assert "Traceback" not in marker["message"]


def test_a_leg_its_delegating_session_cancelled_renders_aborted_marker():
    turns = [_user("h1"), _assistant("a1")]
    traceback = "sessions.executor.run.RunStoppedError\nTraceback (most recent call last): ..."
    runs = [
        _run(
            "r1",
            trigger_type=SessionOrigin.DELEGATED_JOB,
            status=RunStatus.FAILED,
            error_message=traceback,
            is_cancelled=True,
        )
    ]
    assert annotate_transcript(turns, runs)[-1] == {
        "id": "run-status-r1",
        "role": "run_status",
        "status": "aborted",
        "message": CANCELLED_BY_COORDINATOR_MESSAGE,
    }


@pytest.mark.parametrize("trigger_type", [SessionOrigin.API_JOB, SessionOrigin.CHAT])
@pytest.mark.parametrize("reason", [NOT_STARTED_MERGED, NOT_STARTED_CLOSED])
def test_a_merge_request_job_that_never_ran_renders_an_aborted_marker_with_why(reason, trigger_type):
    run = _run("r1", status=RunStatus.FAILED, error_message=reason, trigger_type=trigger_type)

    marker = annotate_transcript([], [run])[-1]

    assert (marker["status"], marker["message"]) == ("aborted", reason)


@pytest.mark.parametrize("label", [NOT_RUN_MERGED, NOT_RUN_CLOSED])
def test_a_leg_follow_up_not_run_renders_an_aborted_marker_with_why(label):
    turns = [_user("h1"), _assistant("a1")]
    runs = [_run("r1", trigger_type=SessionOrigin.DELEGATED_JOB, status=RunStatus.FAILED, error_message=label)]

    assert annotate_transcript(turns, runs)[-1] == {
        "id": "run-status-r1",
        "role": "run_status",
        "status": "aborted",
        "message": label,
    }


def test_a_background_run_its_owner_stopped_is_not_blamed_on_a_coordinator():
    turns = [_user("h1"), _assistant("a1")]
    runs = [
        _run(
            "r1",
            trigger_type=SessionOrigin.PIPELINE_WEBHOOK,
            status=RunStatus.FAILED,
            error_message=CANCELLED_BY_USER_MESSAGE,
            is_cancelled=True,
        )
    ]
    assert annotate_transcript(turns, runs)[-1]["message"] == CANCELLED_BY_USER_MESSAGE


def test_chat_failed_run_renders_error_message_verbatim():
    # Chat runs use the streamer's fixed, user-safe constants — render verbatim.
    turns = [_user("h1"), _assistant("a1")]
    runs = [_run("r1", trigger_type=SessionOrigin.CHAT, status=RunStatus.FAILED, error_message=INTERRUPTED_MESSAGE)]
    result = annotate_transcript(turns, runs)
    marker = result[-1]
    assert marker["role"] == "run_status"
    assert marker["message"] == INTERRUPTED_MESSAGE


def test_a_chat_message_the_inbox_ran_never_renders_its_raw_error():
    """It ran as a task, whose failure stores the exception and traceback."""
    turns = [_user("h1"), _assistant("a1")]
    error = "sessions.executor.run.RunStoppedError\nTraceback (most recent call last): ..."
    runs = [_run("r1", trigger_type=SessionOrigin.CHAT, status=RunStatus.FAILED, error_message=error)]
    marker = annotate_transcript(turns, runs)[-1]
    assert (marker["status"], marker["message"]) == ("failed", RUN_FAILED_MESSAGE)


def test_a_chat_message_the_inbox_ran_and_its_owner_stopped_reads_as_stopped():
    turns = [_user("h1"), _assistant("a1")]
    runs = [
        _run(
            "r1",
            trigger_type=SessionOrigin.CHAT,
            status=RunStatus.FAILED,
            error_message="sessions.executor.run.RunStoppedError",
            is_cancelled=True,
        )
    ]
    marker = annotate_transcript(turns, runs)[-1]
    assert (marker["status"], marker["message"], marker["silent"]) == ("aborted", CANCELLED_BY_USER_MESSAGE, True)


def test_chat_failed_run_with_empty_error_message_falls_back_to_generic():
    """CHAT run that FAILED with error_message="" → transcript.py:26 fallback to RUN_FAILED_MESSAGE.
    Guards the ``run.error_message or RUN_FAILED_MESSAGE`` branch in ``_marker``."""
    turns = [_user("h1"), _assistant("a1")]
    runs = [_run("r1", trigger_type=SessionOrigin.CHAT, status=RunStatus.FAILED, error_message="")]
    result = annotate_transcript(turns, runs)
    marker = result[-1]
    assert marker["role"] == "run_status"
    assert marker["status"] == "failed"
    assert marker["message"] == RUN_FAILED_MESSAGE


def test_synthetic_turns_marker_only_when_no_prompt():
    """_synthetic_turns with prompt="" and unmatched message_id → result is exactly [marker],
    no synthetic user turn. Tests the ``if not run.prompt`` branch in ``_prompt_turns``."""
    runs = [_run("r1", message_id="missing-id", status=RunStatus.FAILED, error_message=RUN_FAILED_MESSAGE, prompt="")]
    result = annotate_transcript([], runs)
    assert len(result) == 1
    assert result[0] == {
        "id": "run-status-r1",
        "role": "run_status",
        "status": "failed",
        "message": RUN_FAILED_MESSAGE,
        "rebuilt": True,
        "run_id": "r1",
    }


def test_interrupted_run_renders_aborted_marker():
    # A stale-takeover / process shutdown records INTERRUPTED_MESSAGE. It is a neutral,
    # non-failure termination and must render as the grey "aborted" marker (not the red
    # failure chip), same class as an explicit user cancel.
    turns = [_user("h1"), _assistant("a1")]
    runs = [_run("r1", message_id="h1", status=RunStatus.FAILED, error_message=INTERRUPTED_MESSAGE)]
    result = annotate_transcript(turns, runs)
    assert result[-1] == {
        "id": "run-status-r1",
        "role": "run_status",
        "status": "aborted",
        "message": INTERRUPTED_MESSAGE,
    }


@pytest.mark.parametrize("trigger_type", [SessionOrigin.PIPELINE_WEBHOOK, SessionOrigin.API_JOB])
def test_a_background_run_a_worker_shutdown_interrupted_renders_aborted_marker(trigger_type):
    turns = [_user("h1"), _assistant("a1")]
    runs = [
        _run(
            "r1",
            trigger_type=trigger_type,
            status=RunStatus.FAILED,
            error_message=INTERRUPTED_MESSAGE,
            is_interrupted=True,
        )
    ]
    marker = annotate_transcript(turns, runs)[-1]
    assert (marker["status"], marker["message"]) == ("aborted", INTERRUPTED_MESSAGE)


@pytest.mark.parametrize(
    ("trigger_type", "stored", "fields", "expected"),
    [
        (SessionOrigin.CHAT, CANCELLED_BY_USER_MESSAGE, {"is_cancelled": True}, ("aborted", "Parado pelo utilizador.")),
        (
            SessionOrigin.API_JOB,
            INTERRUPTED_MESSAGE,
            {"is_interrupted": True},
            ("aborted", "A execução foi interrompida."),
        ),
        (SessionOrigin.CHAT, "Traceback: raw", {}, ("failed", "A execução falhou.")),
        (SessionOrigin.DELEGATED_JOB, NOT_RUN_MERGED, {}, ("aborted", "Não executado: merge request integrado")),
    ],
)
def test_a_reloaded_marker_reads_in_the_readers_language_from_its_stored_identifier(
    trigger_type, stored, fields, expected
):
    entries = {
        CANCELLED_BY_USER_MESSAGE: "Parado pelo utilizador.",
        INTERRUPTED_MESSAGE: "A execução foi interrompida.",
        RUN_FAILED_MESSAGE: "A execução falhou.",
        NOT_RUN_MERGED: "Não executado: merge request integrado",
    }
    run = _run("r1", trigger_type=trigger_type, status=RunStatus.FAILED, error_message=stored, **fields)

    with translation_stub.catalog(entries, "pt"):
        marker = annotate_transcript([_user("h1"), _assistant("a1")], [run])[-1]

    assert (marker["status"], marker["message"]) == expected
    assert run.error_message == stored


def test_message_id_match_flushes_intervening_unowned_segment():
    # A run whose message_id matches a segment *past* the cursor forces the intervening,
    # run-less segment to flush first so ordering is preserved. Covers the
    # ``while cursor < matched`` skip-flush branch (only one run, matching the 2nd turn).
    turns = [_user("h1"), _assistant("a1"), _user("h2"), _assistant("a2")]
    runs = [_run("r2", message_id="h2", status=RunStatus.FAILED, error_message=RUN_FAILED_MESSAGE)]
    result = annotate_transcript(turns, runs)
    assert [t["id"] for t in result] == ["h1", "a1", "h2", "a2", "run-status-r2"]


def test_trailing_segments_without_runs_are_flushed():
    # Fewer runs than user turns (e.g. a pruned/legacy run row): the turns no run owns must
    # still render. Covers the final ``while cursor < len(segments)`` trailing flush.
    turns = [_user("h1"), _assistant("a1"), _user("h2"), _assistant("a2")]
    runs = [_run("r1", message_id="h1", status=RunStatus.FAILED, error_message="e1")]
    result = annotate_transcript(turns, runs)
    assert [t["id"] for t in result] == ["h1", "a1", "run-status-r1", "h2", "a2"]


def test_leading_non_user_turn_buckets_into_head_segment():
    # A transcript starting with a non-user turn (rare) buckets into an anonymous head
    # segment (user_id=None) that no message_id can match; it is flushed positionally so it
    # is never dropped, and a later run still matches its own user turn.
    turns = [_assistant("a0"), _user("h1"), _assistant("a1")]
    runs = [_run("r1", message_id="h1", status=RunStatus.FAILED, error_message="e1")]
    result = annotate_transcript(turns, runs)
    assert [t["id"] for t in result] == ["a0", "h1", "a1", "run-status-r1"]


def test_empty_transcript_recovers_every_failed_run():
    # Expired/lapsed checkpoint (no turns): each FAILED run is recovered as prompt + marker,
    # so the view renders the history instead of a bare expired banner.
    runs = [
        _run("r1", message_id="h1", status=RunStatus.FAILED, error_message="e1", prompt="first ask"),
        _run("r2", message_id="h2", status=RunStatus.FAILED, error_message="e2", prompt="second ask"),
    ]
    result = annotate_transcript([], runs)
    assert [t["id"] for t in result] == ["run-r1", "run-status-r1", "run-r2", "run-status-r2"]
    assert result[0]["segments"][0]["content"] == "first ask"
    assert result[2]["segments"][0]["content"] == "second ask"


def test_a_runs_setup_lands_on_its_first_turn():
    turns = [_user("m1"), {"id": "a1", "role": "assistant", "segments": []}, _user("m2")]
    runs = [_run("r1", message_id="m1", setup=setup_listing()), _run("r2", message_id="m2")]

    first, answer, second = annotate_transcript(turns, runs)

    assert first["setup"] == setup_listing()
    assert "setup" not in answer
    assert "setup" not in second


@pytest.mark.parametrize("prompt", ["fix X", ""])
def test_a_run_that_failed_to_get_ready_shows_its_setup(prompt):
    run = _run("r1", status=RunStatus.FAILED, message_id="gone", prompt=prompt, setup=setup_listing(outcome="failed"))

    turns = annotate_transcript([], [run])

    assert [turn.get("setup") for turn in turns] == [setup_listing(outcome="failed"), *[None] * (len(turns) - 1)]


def test_the_slot_holder_shows_its_setup_before_its_turn_is_checkpointed():
    holder = _run(
        "r1", status=RunStatus.RUNNING, prompt="fix X", trigger_type=SessionOrigin.UI_JOB, setup=setup_listing()
    )

    assert annotate_transcript([], [holder], _holding(holder))[0]["setup"] == setup_listing()


def test_a_slot_holder_without_a_prompt_opens_a_run_of_its_own():
    finished = _run("r1", setup=setup_listing())
    holder = _run("r2", status=RunStatus.RUNNING, trigger_type=SessionOrigin.MR_WEBHOOK)

    *_, opening = annotate_transcript([_user("m1"), _assistant("a1")], [finished, holder], _holding(holder))

    assert (opening["role"], opening["segments"], opening["run_id"]) == ("assistant", [], "r2")


def test_a_background_run_that_never_got_ready_owns_no_later_turn():
    failed = _run("r1", status=RunStatus.FAILED, prompt="fix X", setup=setup_listing(outcome="failed"))
    retried = _run("r2", message_id="m2", setup=setup_listing())

    turns = annotate_transcript([_user("m2"), _assistant("a2")], [failed, retried])

    assert [(turn["id"], turn.get("setup")) for turn in turns] == [
        ("run-r1", setup_listing(outcome="failed")),
        ("run-status-r1", None),
        ("m2", setup_listing()),
        ("a2", None),
    ]


def test_a_job_daiv_did_not_start_shows_no_setup():
    run = _run(
        "r1",
        status=RunStatus.FAILED,
        prompt="fix X",
        error_message=NOT_STARTED_MERGED,
        setup=setup_listing(outcome="failed"),
    )

    assert not any("setup" in turn for turn in annotate_transcript([], [run]))


@pytest.mark.django_db
def test_an_expired_sessions_prompts_show_no_setup():
    session = _db_session()
    finished = _db_run(session, prompt="fix X", setup=setup_listing())
    failed = _db_run(session, status=RunStatus.FAILED, prompt="fix Y", setup=setup_listing())

    shown = annotate_transcript([], [finished, failed])
    turns = [*shown, *expired_run_turns([finished, failed], shown)]

    assert {turn["run_id"] for turn in turns if "run_id" in turn} == {str(finished.id), str(failed.id)}
    assert not any("setup" in turn for turn in turns)


def test_slot_holder_not_checkpointed_yet_shows_its_prompt_without_a_marker():
    holder = _run("r1", status=RunStatus.RUNNING, prompt="please fix X", trigger_type=SessionOrigin.UI_JOB)
    assert annotate_transcript([], [holder], _holding(holder)) == [
        {"id": "run-r1", "role": "user", "segments": [{"type": "text", "content": "please fix X"}], "run_id": "r1"}
    ]


@pytest.mark.parametrize("status", [RunStatus.READY, RunStatus.QUEUED, RunStatus.RUNNING])
def test_run_not_started_shows_its_prompt_as_pending(status):
    run = _run("r1", status=status, prompt="please fix X", trigger_type=SessionOrigin.UI_JOB)
    assert annotate_transcript([], [run], SessionActivity(in_flight=True, waiting=(run,))) == [
        {
            "id": "run-r1",
            "role": "user",
            "segments": [{"type": "text", "content": "please fix X"}],
            "pending": True,
            "run_id": "r1",
        }
    ]


@pytest.mark.parametrize("status", [RunStatus.READY, RunStatus.QUEUED, RunStatus.RUNNING])
def test_unfinished_run_of_a_session_no_longer_in_flight_contributes_nothing(status):
    runs = [_run("r1", status=status, prompt="please fix X", trigger_type=SessionOrigin.UI_JOB)]
    assert annotate_transcript([], runs) == []


@pytest.mark.parametrize("status", [RunStatus.QUEUED, RunStatus.RUNNING])
def test_run_behind_the_holder_stays_hidden_and_owns_no_turn(status):
    behind = _run("r1", status=status, prompt="second ask", trigger_type=SessionOrigin.API_JOB)
    holder = _run("r2", status=RunStatus.RUNNING, trigger_type=SessionOrigin.MR_WEBHOOK, created_at=CREATED_AT)
    turns = [_user("h1"), _assistant("a1")]

    result = annotate_transcript(turns, [behind, holder], _holding(holder))

    assert [t["id"] for t in result] == ["h1", "a1"]
    assert result[0]["sent_at"] == CREATED_AT.isoformat()


def test_unmatched_message_id_logs_only_for_finished_runs(caplog):
    # A FAILED or RUNNING run reaching synthetic recovery is the designed path (turn not
    # checkpointed, or not yet) → silent. A finished run whose message_id matches nothing is
    # anomalous (it should own a checkpointed turn) → warn so a correlation bug is visible.
    turns = [_user("h1"), _assistant("a1")]
    failed = _run("rf", message_id="gone", status=RunStatus.FAILED, error_message="e", prompt="p")
    running = _run("rr", message_id="pending", status=RunStatus.RUNNING, prompt="p")
    with caplog.at_level(logging.WARNING, logger="daiv.sessions"):
        annotate_transcript(turns, [failed])
        annotate_transcript(turns, [running])
    assert not caplog.records

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="daiv.sessions"):
        result = annotate_transcript(turns, [_run("rs", message_id="gone", status=RunStatus.SUCCESSFUL)])
    assert [t["id"] for t in result] == ["h1", "a1"]  # finished run contributes nothing
    assert any("no matching" in r.message and "gone" in r.getMessage() for r in caplog.records)


def test_started_at_stamped_on_the_runs_user_turn():
    turns = [_user("h1"), _assistant("a1")]
    runs = [_run("r1", message_id="h1", created_at=CREATED_AT, started_at=STARTED_AT, finished_at=FINISHED_AT)]
    result = annotate_transcript(turns, runs)
    assert result[0]["started_at"] == STARTED_AT.isoformat()
    assert "started_at" not in result[1]


def test_started_at_absent_for_a_run_that_never_started():
    turns = [_user("h1"), _assistant("a1")]
    runs = [_run("r1", message_id="h1", created_at=CREATED_AT, started_at=None, finished_at=FINISHED_AT)]
    assert all("started_at" not in t for t in annotate_transcript(turns, runs))


# --- Run-level sent/received timestamp stamping ---------------------------------


def test_sent_and_received_stamped_on_run_boundaries():
    # A completed run brackets its exchange: sent_at (created_at) on the owning user
    # turn, received_at (finished_at) on the run's last turn — machine ISO-8601.
    turns = [_user("h1"), _assistant("a1")]
    runs = [_run("r1", message_id="h1", created_at=CREATED_AT, finished_at=FINISHED_AT)]
    result = annotate_transcript(turns, runs)
    assert result[0]["id"] == "h1"
    assert result[0]["sent_at"] == CREATED_AT.isoformat()
    assert "received_at" not in result[0]
    assert result[1]["id"] == "a1"
    assert result[1]["received_at"] == FINISHED_AT.isoformat()
    assert "sent_at" not in result[1]


def test_received_absent_when_finished_at_is_none():
    # In-flight run (created but not finished): sent_at shows, no received_at anywhere.
    turns = [_user("h1"), _assistant("a1")]
    runs = [_run("r1", message_id="h1", created_at=CREATED_AT, finished_at=None)]
    result = annotate_transcript(turns, runs)
    assert result[0]["sent_at"] == CREATED_AT.isoformat()
    assert all("received_at" not in t for t in result)


def test_single_received_for_multiple_assistant_turns():
    # One run producing several assistant turns gets exactly one received_at, on the
    # segment's last turn; intermediate turns get neither timestamp.
    turns = [_user("h1"), _assistant("a1"), _assistant("a2")]
    runs = [_run("r1", message_id="h1", created_at=CREATED_AT, finished_at=FINISHED_AT)]
    result = annotate_transcript(turns, runs)
    assert result[0]["sent_at"] == CREATED_AT.isoformat()
    assert "received_at" not in result[1]  # intermediate assistant turn
    assert "sent_at" not in result[1]
    assert result[2]["received_at"] == FINISHED_AT.isoformat()
    assert [t for t in result if t.get("received_at")] == [result[2]]


def test_ordinal_fallback_stamps_sent_at():
    # Background/legacy run (no message_id) matched by ordinal still carries sent_at on
    # its user turn and received_at on its last turn.
    turns = [_user("h1"), _assistant("a1")]
    runs = [_run("r1", created_at=CREATED_AT, finished_at=FINISHED_AT)]
    result = annotate_transcript(turns, runs)
    assert result[0]["sent_at"] == CREATED_AT.isoformat()
    assert result[1]["received_at"] == FINISHED_AT.isoformat()


def test_synthetic_recovered_user_turn_carries_sent_at():
    # A FAILED run recovered via _synthetic_turns (its message never checkpointed) still
    # carries sent_at on the recovered prompt turn; the status marker gets no received_at.
    runs = [
        _run(
            "r1",
            message_id="missing",
            status=RunStatus.FAILED,
            error_message="boom",
            prompt="please fix X",
            created_at=CREATED_AT,
            finished_at=FINISHED_AT,
        )
    ]
    result = annotate_transcript([], runs)
    assert [t["id"] for t in result] == ["run-r1", "run-status-r1"]
    assert result[0]["sent_at"] == CREATED_AT.isoformat()
    assert "received_at" not in result[1]  # the run_status marker is not a real turn


def test_stamping_is_noop_without_run_timestamps():
    # Guard: runs lacking created_at/finished_at (the default helper shape used by the
    # pre-existing tests) add no new keys, so the old exact-turn assertions still hold.
    turns = [_user("h1"), _assistant("a1")]
    result = annotate_transcript(turns, [_run("r1", message_id="h1")])
    assert result == [{**_user("h1"), "run_id": "r1"}, _assistant("a1")]
    assert all("sent_at" not in t and "received_at" not in t for t in result)


def test_sent_at_not_stamped_on_assistant_first_head_segment():
    # A leading non-user turn buckets into the anonymous head segment (user_id=None),
    # reachable only by ordinal fallback. The role guard must keep sent_at off its
    # assistant turn; a regression dropping the guard would stamp sent_at on an AI turn.
    turns = [_assistant("a0"), _user("h1"), _assistant("a1")]
    runs = [_run("r1", created_at=CREATED_AT, finished_at=FINISHED_AT)]
    result = annotate_transcript(turns, runs)
    assert [t["id"] for t in result] == ["a0", "h1", "a1"]
    assert "sent_at" not in result[0]  # assistant-first head turn: guard declines sent_at
    assert result[0]["received_at"] == FINISHED_AT.isoformat()
    assert all("sent_at" not in t for t in result)


@pytest.mark.parametrize("trigger_type", [SessionOrigin.DELEGATION_RESUME, SessionOrigin.PIPELINE_WEBHOOK])
def test_a_prompt_daiv_wrote_is_marked_as_daivs(trigger_type):
    turns = [_user("u1"), _assistant("a1"), _user("u2", "The sub-jobs you delegated have finished"), _assistant("a2")]
    runs = [_run("r1", message_id="u1"), _run("r2", trigger_type=trigger_type)]

    result = annotate_transcript(turns, runs)

    assert (result[2]["author"], result[2]["origin"]) == ("daiv", trigger_type)
    assert "author" not in result[0]
    assert "author" not in result[3]


@pytest.mark.parametrize("trigger_type", [SessionOrigin.CHAT, SessionOrigin.SCHEDULE, SessionOrigin.MR_WEBHOOK])
def test_a_prompt_a_person_wrote_is_not_marked(trigger_type):
    result = annotate_transcript([_user("u1"), _assistant("a1")], [_run("r1", trigger_type=trigger_type)])

    assert "author" not in result[0]


def test_a_recovered_prompt_daiv_wrote_is_marked_as_daivs():
    run = _run(
        "r1", status=RunStatus.FAILED, prompt="The sub-jobs you delegated", trigger_type=SessionOrigin.DELEGATION_RESUME
    )

    result = annotate_transcript([], [run])

    assert (result[0]["role"], result[0]["author"]) == ("user", "daiv")


def test_each_run_anchors_its_first_turn():
    turns = [_user("h1"), _assistant("a1"), _user("h2"), _assistant("a2"), _assistant("a3")]
    runs = [_run("r1", message_id="h1"), _run("r2", message_id="h2")]

    result = annotate_transcript(turns, runs)

    assert [(t["id"], t.get("run_id")) for t in result] == [
        ("h1", "r1"),
        ("a1", None),
        ("h2", "r2"),
        ("a2", None),
        ("a3", None),
    ]


def test_ordinal_matched_run_anchors_its_first_turn():
    result = annotate_transcript([_user("h1"), _assistant("a1")], [_run("r1")])

    assert result[0]["run_id"] == "r1"


def test_recovered_failed_run_anchors_its_prompt_not_its_marker():
    run = _run("r1", status=RunStatus.FAILED, message_id="lost", prompt="do it")

    prompt, marker = annotate_transcript([], [run])

    assert (prompt["run_id"], "run_id" in marker) == ("r1", False)


def _db_run(session: Session, **kwargs) -> Run:
    fields = {"trigger_type": SessionOrigin.UI_JOB, "repo_id": session.repo_id, "status": RunStatus.SUCCESSFUL}
    return Run.objects.create(session=session, **{**fields, **kwargs})


def _db_session() -> Session:
    return Session.objects.create(thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="group/repo")


@pytest.mark.django_db
def test_expired_run_turns_synthesizes_a_publish_turn_per_run_with_artifacts():
    session = _db_session()
    first, empty, last = _db_run(session), _db_run(session), _db_run(session)
    report = make_artifact(first, filename="report.md", title="Findings")
    chart = make_artifact(first, filename="chart.png")
    page = make_artifact(last, filename="audit.html", title="Audit")

    result = expired_run_turns([first, empty, last], [])

    def segment(artifact):
        return {
            "type": "tool_call",
            "id": f"artifact-{artifact.id}",
            "name": "publish_artifact",
            "args": "",
            "result": json.dumps({"status": "published", **serialize_artifact(artifact).model_dump()}),
            "status": "done",
        }

    assert result == [
        {
            "id": f"run-{first.id}-artifacts",
            "role": "assistant",
            "segments": [segment(report), segment(chart)],
            "run_id": str(first.id),
        },
        {"id": f"run-{last.id}-artifacts", "role": "assistant", "segments": [segment(page)], "run_id": str(last.id)},
    ]


@pytest.mark.django_db
def test_expired_run_turns_artifact_segments_carry_the_build_turns_tool_call_keys():
    run = _db_run(_db_session())
    make_artifact(run)
    built = build_turns([AIMessage(content="", tool_calls=[{"id": "t1", "name": "publish_artifact", "args": {}}])])

    (turn,) = expired_run_turns([run], [])

    assert turn.keys() - {"run_id"} == built[0].keys()
    assert turn["segments"][0].keys() == built[0]["segments"][0].keys()


@pytest.mark.django_db
def test_expired_run_turns_mark_a_revised_artifact_updated():
    run = _db_run(_db_session())
    artifact = make_artifact(run)
    RunArtifact.objects.filter(pk=artifact.pk).update(updated_at=timezone.now())

    (turn,) = expired_run_turns([run], [])

    assert json.loads(turn["segments"][0]["result"])["status"] == "updated"


@pytest.mark.django_db
def test_expired_run_turns_leave_the_anchor_to_a_run_already_shown():
    session = _db_session()
    failed, published = _db_run(session), _db_run(session)
    make_artifact(failed)
    make_artifact(published)
    shown = [{"id": f"run-{failed.id}", "role": "user", "segments": [], "run_id": str(failed.id)}]

    result = expired_run_turns([failed, published], shown)

    assert [turn.get("run_id") for turn in result] == [None, str(published.id)]


@pytest.mark.django_db
def test_expired_run_turns_restore_a_finished_runs_prompt_ahead_of_its_artifacts():
    run = _db_run(_db_session(), prompt="audit it", finished_at=timezone.now())
    make_artifact(run)

    prompt, artifacts = expired_run_turns([run], [])

    assert (prompt["id"], prompt["run_id"], prompt["segments"][0]["content"]) == (
        f"run-{run.id}",
        str(run.id),
        "audit it",
    )
    assert ("run_id" in artifacts, artifacts["received_at"]) == (False, run.finished_at.isoformat())


@pytest.mark.django_db
def test_expired_run_turns_restore_no_prompt_for_a_run_already_shown():
    run = _db_run(_db_session(), prompt="go")
    shown = [{"id": f"run-{run.id}", "role": "user", "segments": [], "run_id": str(run.id)}]

    assert expired_run_turns([run], shown) == []


@pytest.mark.django_db
def test_expired_run_turns_restore_no_prompt_for_an_unfinished_run():
    run = _db_run(_db_session(), prompt="go", status=RunStatus.QUEUED)

    assert expired_run_turns([run], []) == []


@pytest.mark.django_db
def test_expired_run_turns_query_once_for_every_run(django_assert_num_queries):
    session = _db_session()
    runs = [_db_run(session) for _ in range(3)]
    for run in runs:
        make_artifact(run, filename="a.md")
        make_artifact(run, filename="b.md")
    Site.objects.get_current()
    runs = list(Run.objects.filter(pk__in=[r.pk for r in runs]).order_by("created_at"))

    with django_assert_num_queries(1):
        assert len(expired_run_turns(runs, [])) == 3


def _failed(rid="r1", **kwargs):
    return _run(rid, **{"status": RunStatus.FAILED, "error_message": RUN_FAILED_MESSAGE, "prompt": "fix it", **kwargs})


def test_retry_message_asks_again_when_the_failed_run_is_in_the_checkpoint():
    runs = [_failed(message_id="h1")]

    assert retry_message(annotate_transcript([_user("h1", "fix it"), _assistant("a1")], runs), runs) == RETRY_MESSAGE


@pytest.mark.parametrize("trigger_type", [SessionOrigin.CHAT, SessionOrigin.UI_JOB])
def test_retry_message_resends_the_prompt_of_a_run_that_never_checkpointed(trigger_type):
    runs = [_failed(message_id="h1", trigger_type=trigger_type)]

    assert retry_message(annotate_transcript([], runs), runs) == "fix it"


def test_retry_message_offers_nothing_for_a_cut_chat_prompt_that_never_checkpointed():
    runs = [_failed(message_id="h1", prompt="x" * CHAT_PROMPT_MAX_LENGTH)]

    assert retry_message(annotate_transcript([], runs), runs) == ""


def test_retry_message_looks_at_the_newest_run_only():
    runs = [_failed("r1", message_id="h1"), _run("r2", message_id="h2")]
    turns = annotate_transcript([_user("h1"), _assistant("a1"), _user("h2"), _assistant("a2")], runs)

    assert retry_message(turns, runs) == ""


@pytest.mark.parametrize(
    "run",
    [
        _run("r1", status=RunStatus.FAILED, error_message=CANCELLED_BY_USER_MESSAGE, prompt="fix it"),
        _run("r1", status=RunStatus.FAILED, error_message=INTERRUPTED_MESSAGE, prompt="fix it"),
        _failed(trigger_type=SessionOrigin.API_JOB, is_cancelled=True),
        _failed(trigger_type=SessionOrigin.ISSUE_WEBHOOK),
        _failed(trigger_type=SessionOrigin.DELEGATED_JOB),
        _failed(trigger_type=SessionOrigin.API_JOB, runs_alone=True),
    ],
    ids=["user-cancel", "interrupted", "coordinator-cancel", "issue-webhook", "delegated", "merge-request-job"],
)
def test_retry_message_offers_nothing_for_a_stopped_run_or_one_a_chat_turn_cannot_stand_in_for(run):
    assert retry_message(annotate_transcript([], [run]), [run]) == ""


def test_retry_message_offers_nothing_without_runs():
    assert retry_message([], []) == ""


def skill_segment(name, key="skill", call_id="t1"):
    return tool_call_segment({"id": call_id, "name": "skill", "args": {key: name}})


@pytest.mark.django_db
@pytest.mark.parametrize(
    "source,scope,linked",
    [
        ("builtin", None, True),
        ("global", SkillScope.GLOBAL, True),
        ("global", None, False),
        ("global", SkillScope.USER, False),
        ("repo", None, False),
    ],
)
def test_skill_calls_link_to_their_skills_page(source, scope, linked, member_user):
    thread_id = uuid.uuid4()
    SkillInvocation.objects.create(name="systematic-debugging", source=source, repo_slug="a/b", thread_id=thread_id)
    if scope is not None:
        owner = member_user if scope == SkillScope.USER else None
        skill = Skill.objects.create(name="systematic-debugging", scope=scope, user=owner, size_bytes=1, file_count=1)
        address = {"pk": skill.pk}
    else:
        address = {"name": "systematic-debugging"}
    turns = [{"role": "assistant", "segments": [skill_segment("systematic-debugging")]}]

    mark_skill_links(turns, thread_id, member_user)

    url = turns[0]["segments"][0].get("skill_url")
    assert (url == reverse("skills:detail", kwargs=address)) if linked else url is None


@pytest.mark.django_db
def test_a_personal_skill_links_for_those_who_may_open_it(member_user, admin_user, other_user):
    thread_id = uuid.uuid4()
    skill = Skill.objects.create(name="notes", scope=SkillScope.USER, user=member_user, size_bytes=1, file_count=1)
    SkillInvocation.objects.create(
        name="notes", source="personal", repo_slug="a/b", thread_id=thread_id, tool_call_id="t1", skill=skill
    )

    def link(viewer) -> str | None:
        turns = [{"role": "assistant", "segments": [skill_segment("notes")]}]
        mark_skill_links(turns, thread_id, viewer)
        return turns[0]["segments"][0].get("skill_url")

    page = reverse("skills:detail", kwargs={"pk": skill.pk})
    assert [link(viewer) for viewer in (member_user, admin_user, other_user)] == [page, page, None]

    skill.delete()
    Skill.objects.create(name="notes", size_bytes=1, file_count=1)
    assert link(admin_user) is None


@pytest.mark.django_db
def test_each_call_links_to_the_skill_it_used(member_user, admin_user):
    """Two people's skills of one name, and a repository's, in one session."""
    thread_id = uuid.uuid4()
    turns = [{"role": "assistant", "segments": [skill_segment("notes", call_id=f"t{n}") for n in range(3)]}]
    skills = [
        Skill.objects.create(name="notes", scope=SkillScope.USER, user=owner, size_bytes=1, file_count=1)
        for owner in (member_user, admin_user)
    ]
    for n, (source, skill) in enumerate([("personal", skills[0]), ("personal", skills[1]), ("repo", None)]):
        SkillInvocation.objects.create(
            name="notes", source=source, repo_slug="a/b", thread_id=thread_id, tool_call_id=f"t{n}", skill=skill
        )

    mark_skill_links(turns, thread_id, admin_user)

    assert [segment.get("skill_url") for segment in turns[0]["segments"]] == [
        *(reverse("skills:detail", kwargs={"pk": skill.pk}) for skill in skills),
        None,
    ]


@pytest.mark.django_db
class TestPluginSkillLinks:
    FILES = plugin_json(name="demo") | {"skills/hello/SKILL.md": skill_md()}

    @staticmethod
    def _use(plugin, thread_id, call_id="t1", name="demo:hello") -> None:
        use(plugin and plugin.pk, name, thread_id=thread_id, tool_call_id=call_id)

    @staticmethod
    def _links(viewer, thread_id, *names) -> list[tuple[str | None, str | None]]:
        segments = [skill_segment(name, call_id=f"t{n}") for n, name in enumerate(names, 1)]
        mark_skill_links([{"role": "assistant", "segments": segments}], thread_id, viewer)
        return [(segment.get("skill_url"), segment.get("skill_in")) for segment in segments]

    def test_lead_who_can_open_the_plugin_to_its_skills_page(self, member_user, admin_user, other_user):
        thread_id = uuid.uuid4()
        plugin = install(member_user, self.FILES)
        self._use(plugin, thread_id)
        link = (reverse("plugins:skill", args=[plugin.pk, "hello"]), "plugins")

        assert [self._links(viewer, thread_id, "demo:hello") for viewer in (member_user, admin_user, other_user)] == [
            [link],
            [link],
            [(None, None)],
        ]

        plugin.delete()
        assert self._links(admin_user, thread_id, "demo:hello") == [(None, None)]

    def test_are_of_the_plugin_each_call_used(self, member_user, admin_user):
        thread_id = uuid.uuid4()
        plugins = [install(owner, self.FILES) for owner in (member_user, admin_user)]
        for number, plugin in enumerate([*plugins, None], 1):
            self._use(plugin, thread_id, f"t{number}")

        assert [url for url, _ in self._links(admin_user, thread_id, *["demo:hello"] * 4)] == [
            *(reverse("plugins:skill", args=[plugin.pk, "hello"]) for plugin in plugins),
            None,
            None,
        ]

    def test_are_missing_for_a_skill_the_plugin_dropped(self, member_user):
        thread_id = uuid.uuid4()
        self._use(install(member_user, self.FILES), thread_id, name="demo:gone")

        assert self._links(member_user, thread_id, "demo:gone") == [(None, None)]

    def test_take_two_queries_however_many_calls(self, member_user, django_assert_num_queries):
        thread_id = uuid.uuid4()
        plugin = install(member_user, self.FILES)
        for number in range(1, 4):
            self._use(plugin, thread_id, f"t{number}")

        with django_assert_num_queries(2):
            links = self._links(member_user, thread_id, *["demo:hello"] * 3)
        assert all(url for url, _ in links)


@pytest.mark.django_db
def test_a_skill_without_an_invocation_gets_no_link(member_user):
    turns = [{"role": "assistant", "segments": [skill_segment("x")]}]

    mark_skill_links(turns, uuid.uuid4(), member_user)

    assert "skill_url" not in turns[0]["segments"][0]


@pytest.mark.django_db
def test_skill_links_read_the_name_key_and_ignore_other_threads_and_unparseable_args(
    member_user, django_assert_num_queries
):
    thread_id = uuid.uuid4()
    SkillInvocation.objects.create(name="a-skill", source="builtin", repo_slug="a/b", thread_id=thread_id)
    SkillInvocation.objects.create(name="other", source="builtin", repo_slug="a/b", thread_id=uuid.uuid4())
    broken = {**skill_segment("a-skill"), "args": "{not json"}
    turns = [{"role": "assistant", "segments": [skill_segment("a-skill", key="name"), skill_segment("other"), broken]}]

    with django_assert_num_queries(1):
        mark_skill_links(turns, thread_id, member_user)

    linked, other, unparsed = turns[0]["segments"]
    assert linked["skill_url"] == reverse("skills:detail", kwargs={"name": "a-skill"})
    assert "skill_url" not in other
    assert "skill_url" not in unparsed


@pytest.mark.django_db
def test_the_latest_invocation_decides_whether_a_skill_links(member_user):
    thread_id = uuid.uuid4()
    SkillInvocation.objects.create(name="a-skill", source="builtin", repo_slug="a/b", thread_id=thread_id)
    SkillInvocation.objects.create(name="a-skill", source="repo", repo_slug="a/b", thread_id=thread_id)
    turns = [{"role": "assistant", "segments": [skill_segment("a-skill")]}]

    mark_skill_links(turns, thread_id, member_user)

    assert "skill_url" not in turns[0]["segments"][0]


@pytest.mark.django_db
def test_a_thread_id_that_is_not_a_uuid_gets_no_skill_links(member_user, django_assert_num_queries):
    turns = [{"role": "assistant", "segments": [skill_segment("a-skill")]}]

    with django_assert_num_queries(0):
        mark_skill_links(turns, "not-a-uuid", member_user)

    assert "skill_url" not in turns[0]["segments"][0]


def test_opened_result_is_stamped_on_the_runs_last_turn():
    runs = [
        _run(
            "r1",
            message_id="h1",
            publish_status="opened",
            merge_request_iid=1832,
            merge_request_web_url="https://git/mr/1832",
            lines_added=16,
            lines_removed=4,
            files_changed=3,
        )
    ]

    result = annotate_transcript([_user("h1"), _assistant("a1")], runs)

    assert result[-1]["publish"] == [
        {
            "status": "opened",
            "repository": "srtab/daiv",
            "sibling": False,
            "merge_request_title": "",
            "merge_request_iid": 1832,
            "merge_request_web_url": "https://git/mr/1832",
            "lines_added": 16,
            "lines_removed": 4,
            "error": "",
        }
    ]
    assert "publish" not in result[0]


def test_failed_publish_replaces_the_generic_marker_with_its_own_message():
    runs = [
        _run("r1", message_id="h1", status=RunStatus.FAILED, publish_status="failed", publish_error="push_rejected")
    ]

    result = annotate_transcript([_user("h1"), _assistant("a1")], runs)

    assert all(t.get("role") != "run_status" for t in result)
    (entry,) = result[-1]["publish"]
    assert (entry["status"], entry["error"]) == ("failed", "The push was rejected")
    assert entry["id"] == marker_id(runs[0])
    assert entry["lines_added"] is None


@pytest.mark.parametrize("message_id", ["h1", "gone"], ids=["checkpointed", "rebuilt"])
@pytest.mark.parametrize(
    "error_message", [CANCELLED_BY_USER_MESSAGE, INTERRUPTED_MESSAGE], ids=["cancelled", "interrupted"]
)
def test_a_stopped_run_keeps_its_marker_below_its_failed_publish_line(message_id, error_message):
    run = _run(
        "r1",
        message_id=message_id,
        status=RunStatus.FAILED,
        error_message=error_message,
        prompt="fix it",
        publish_status="failed",
        publish_error="unknown",
    )

    result = annotate_transcript([_user("h1"), _assistant("a1")] if message_id == "h1" else [], [run])

    assert [p["status"] for p in result[-2]["publish"]] == ["failed"]
    assert (result[-1]["role"], result[-1]["status"]) == ("run_status", "aborted")


def test_published_then_failed_keeps_the_result_and_the_marker():
    runs = [_run("r1", message_id="h1", status=RunStatus.FAILED, publish_status="pushed", merge_request_iid=7)]

    result = annotate_transcript([_user("h1"), _assistant("a1")], runs)

    assert result[-1]["role"] == "run_status"
    assert [p["status"] for p in result[-2]["publish"]] == ["pushed"]
    assert "id" not in result[-2]["publish"][0]


def test_not_published_result_carries_its_error_but_not_the_sessions_merge_request():
    runs = [
        _run("r1", message_id="h1", publish_status="not_published", publish_error="conflicts", merge_request_iid=12)
    ]

    (entry,) = annotate_transcript([_user("h1"), _assistant("a1")], runs)[-1]["publish"]

    assert (entry["status"], entry["error"]) == ("not_published", "Merge conflicts are left in the changed files")
    assert (entry["merge_request_iid"], entry["merge_request_web_url"]) == (None, "")


def test_failed_publish_with_a_recovered_draft_shows_red_then_opened():
    runs = [
        _run(
            "r1",
            message_id="h1",
            status=RunStatus.FAILED,
            publish_status="failed",
            publish_error="mr_failed",
            pushed_sha="abc",
            code_changes=True,
            merge_request_iid=9,
            merge_request_web_url="https://git/mr/9",
            files_changed=2,
            lines_added=5,
            lines_removed=1,
        )
    ]

    red, draft = annotate_transcript([_user("h1"), _assistant("a1")], runs)[-1]["publish"]

    assert (red["status"], red["lines_added"], red["id"]) == ("failed", None, marker_id(runs[0]))
    assert (draft["status"], draft["merge_request_iid"], draft["lines_added"], draft["error"]) == ("opened", 9, 5, "")
    assert "id" not in draft


def test_failed_publish_on_a_run_that_already_had_an_mr_shows_only_the_red_entry():
    runs = [
        _run(
            "r1",
            message_id="h1",
            status=RunStatus.FAILED,
            publish_status="failed",
            publish_error="push_rejected",
            merge_request_iid=9,
        )
    ]

    publish = annotate_transcript([_user("h1"), _assistant("a1")], runs)[-1]["publish"]

    assert [p["status"] for p in publish] == ["failed"]


def test_a_failed_publish_beside_another_repositorys_does_not_show_the_sessions_earlier_merge_request():
    sibling = {"status": "opened", "repository": "srtab/stack", "merge_request_iid": 3}
    run = _run(
        "r1",
        message_id="h1",
        publish_status="failed",
        publish_error="push_rejected",
        code_changes=True,
        merge_request_iid=9,
        repo_publishes=[sibling],
    )

    publish = annotate_transcript([_user("h1"), _assistant("a1")], [run])[-1]["publish"]

    assert [(p["status"], p["repository"]) for p in publish] == [("failed", "srtab/daiv"), ("opened", "srtab/stack")]


def test_a_push_whose_merge_request_is_pending_does_not_show_the_sessions_earlier_one():
    run = _run(
        "r1",
        message_id="h1",
        publish_status="pushed",
        publish_error="mr_pending",
        merge_request_iid=9,
        merge_request_web_url="https://git/mr/9",
        lines_added=5,
    )

    (entry,) = annotate_transcript([_user("h1"), _assistant("a1")], [run])[-1]["publish"]

    assert (entry["status"], entry["merge_request_iid"], entry["merge_request_web_url"]) == ("pushed", None, "")
    assert (entry["lines_added"], entry["error"]) == (5, "The merge request isn't created yet")


def test_a_draft_recovered_after_the_run_failed_shows_opened_above_the_marker():
    runs = [
        _run(
            "r1",
            message_id="h1",
            status=RunStatus.FAILED,
            publish_status="opened",
            code_changes=True,
            merge_request_iid=9,
            merge_request_web_url="https://git/mr/9",
            files_changed=2,
        )
    ]

    result = annotate_transcript([_user("h1"), _assistant("a1")], runs)

    (entry,) = result[-2]["publish"]
    assert (entry["status"], entry["merge_request_iid"], entry["error"]) == ("opened", 9, "")
    assert result[-1]["role"] == "run_status"


def test_an_old_failed_run_on_a_merge_request_gets_no_result():
    runs = [_run("r1", message_id="h1", status=RunStatus.FAILED, merge_request_iid=9)]

    result = annotate_transcript([_user("h1"), _assistant("a1")], runs)

    assert all("publish" not in t for t in result)


def test_old_runs_get_no_result():
    result = annotate_transcript([_user("h1"), _assistant("a1")], [_run("r1", message_id="h1")])

    assert all("publish" not in t for t in result)


def test_a_run_without_an_assistant_turn_gets_a_carrier_turn_never_the_user_turn():
    runs = [_run("r1", message_id="h1", publish_status="pushed")]

    result = annotate_transcript([_user("h1")], runs)

    assert "publish" not in result[0]
    assert result[-1]["id"] == "run-r1-publish"
    assert result[-1]["role"] == "assistant"
    assert result[-1]["segments"] == []
    assert result[-1]["publish"][0]["status"] == "pushed"


def test_a_rebuilt_failed_run_carries_its_result_on_a_rebuilt_carrier_turn():
    runs = [
        _run(
            "r1",
            status=RunStatus.FAILED,
            message_id="gone",
            prompt="fix it",
            publish_status="failed",
            publish_error="unknown",
        )
    ]

    result = annotate_transcript([], runs)

    assert [t["role"] for t in result] == ["user", "assistant"]
    assert "publish" not in result[0]
    assert result[1]["rebuilt"] is True
    assert result[1]["publish"][0]["error"] == "Couldn't publish the changes"


def test_a_rebuilt_run_that_published_then_failed_puts_the_result_before_its_marker():
    runs = [_run("r1", status=RunStatus.FAILED, message_id="gone", prompt="fix it", publish_status="opened")]

    result = annotate_transcript([], runs)

    assert [t["role"] for t in result] == ["user", "assistant", "run_status"]
    assert "publish" not in result[2]


@pytest.mark.django_db
def test_expired_run_turns_stamp_the_result_on_the_artifacts_turn():
    session = _db_session()
    run = _db_run(session, publish_status="opened", merge_request_iid=4, lines_added=2)
    make_artifact(run, filename="report.md")

    (turn,) = expired_run_turns([run], [])

    assert turn["id"] == f"run-{run.id}-artifacts"
    assert turn["publish"][0]["merge_request_iid"] == 4


@pytest.mark.django_db
def test_expired_run_turns_add_a_carrier_turn_for_a_result_without_artifacts():
    session = _db_session()
    run = _db_run(session, prompt="do it", publish_status="pushed")

    result = expired_run_turns([run], [])

    assert [t["role"] for t in result] == ["user", "assistant"]
    assert "publish" not in result[0]
    assert result[1]["id"] == f"run-{run.id}-publish"
    assert result[1]["publish"][0]["status"] == "pushed"


@pytest.mark.django_db
def test_expired_run_turns_time_the_carrier_turn_as_the_runs_last():
    run = _db_run(_db_session(), prompt="do it", publish_status="pushed", finished_at=FINISHED_AT)

    user, carrier = expired_run_turns([run], [])

    assert "received_at" not in user
    assert carrier["received_at"] == FINISHED_AT.isoformat()


def test_a_rebuilt_runs_carrier_turn_is_timed_as_the_runs_last():
    runs = [
        _run(
            "r1",
            status=RunStatus.FAILED,
            message_id="gone",
            prompt="fix it",
            publish_status="pushed",
            finished_at=FINISHED_AT,
        )
    ]

    user, carrier, marker = annotate_transcript([], runs)

    assert "received_at" not in user and "received_at" not in marker
    assert carrier["received_at"] == FINISHED_AT.isoformat()


def test_a_checkpointed_run_without_an_assistant_turn_times_its_carrier_turn():
    runs = [_run("r1", message_id="h1", publish_status="pushed", finished_at=FINISHED_AT)]

    user, carrier = annotate_transcript([_user("h1")], runs)

    assert "received_at" not in user
    assert carrier["received_at"] == FINISHED_AT.isoformat()


SIBLING_OPENED = {
    "status": "opened",
    "repository": "srtab/daiv",
    "sibling": True,
    "merge_request_iid": 101,
    "merge_request_web_url": "https://git/mr/101",
    "merge_request_title": "Add it",
    "files_changed": 2,
    "lines_added": 5,
    "lines_removed": 1,
    "error_kind": None,
}
SIBLING_FAILED = {**SIBLING_OPENED, "status": "failed", "repository": "srtab/daiv-stack", "error_kind": "push_rejected"}


def _publish_of(run):
    return annotate_transcript([_user("h1"), _assistant("a1")], [run])[-1]["publish"]


def test_every_repository_gets_a_publish_entry_main_first_then_the_extras_in_order():
    run = _run(
        "r1",
        message_id="h1",
        publish_status="pushed",
        merge_request_iid=7,
        merge_request_title="Main title",
        repo_publishes=[SIBLING_OPENED, SIBLING_FAILED],
    )

    main, opened, failed = _publish_of(run)

    assert (main["repository"], main["sibling"], main["merge_request_title"]) == ("srtab/daiv", False, "Main title")
    assert (opened["sibling"], opened["merge_request_iid"], opened["merge_request_title"]) == (True, 101, "Add it")
    assert (failed["repository"], failed["sibling"], failed["error"]) == (
        "srtab/daiv-stack",
        True,
        "The push was rejected",
    )
    assert "id" not in failed
    assert failed["merge_request_iid"] is None


def test_a_run_with_only_extra_repository_results_still_gets_their_entries():
    run = _run("r1", message_id="h1", repo_publishes=[SIBLING_OPENED])

    (entry,) = _publish_of(run)

    assert (entry["sibling"], entry["status"]) == (True, "opened")


def test_a_run_with_no_results_gets_no_publish_entries():
    result = annotate_transcript([_user("h1"), _assistant("a1")], [_run("r1", message_id="h1")])

    assert "publish" not in result[-1]


def test_malformed_extra_repository_results_are_skipped():
    run = _run("r1", message_id="h1", repo_publishes=["x", {"repository": "a/b"}, SIBLING_OPENED])

    assert [e["repository"] for e in _publish_of(run)] == ["srtab/daiv"]


def test_a_main_failure_keeps_the_retry_anchor_and_the_extras_follow_it():
    run = _run(
        "r1",
        message_id="h1",
        status=RunStatus.FAILED,
        publish_status="failed",
        publish_error="mr_failed",
        repo_publishes=[SIBLING_FAILED],
    )

    red, extra = _publish_of(run)

    assert red["id"] == marker_id(run)
    assert "id" not in extra


def test_server_and_live_entries_have_the_same_keys():
    server = _publish_of(_run("r1", message_id="h1", publish_status="opened", repo_publishes=[SIBLING_FAILED]))
    assert {frozenset(e) - {"id"} for e in server} == {frozenset(LIVE_ENTRY_KEYS)}


def test_retry_stays_offered_on_a_failed_publish_run_and_its_red_entry_is_the_retry_anchor():
    runs = [_run("r1", message_id="h1", status=RunStatus.FAILED, publish_status="failed", publish_error="mr_failed")]

    turns = annotate_transcript([_user("h1", "fix it"), _assistant("a1")], runs)

    assert retry_message(turns, runs) == RETRY_MESSAGE
    assert turns[-1]["publish"][0]["id"] == marker_id(runs[0])


@pytest.mark.django_db
@pytest.mark.parametrize("with_artifact", [False, True])
def test_expired_run_turns_do_not_stamp_a_result_an_already_rebuilt_run_carries(with_artifact):
    session = _db_session()
    run = _db_run(
        session,
        status=RunStatus.FAILED,
        prompt="fix it",
        message_id="gone",
        publish_status="failed",
        publish_error="unknown",
    )
    if with_artifact:
        make_artifact(run, filename="report.md")
    shown = annotate_transcript([], [run])

    turns = [*shown, *expired_run_turns([run], shown)]

    assert sum("publish" in turn for turn in turns) == 1
    assert len({turn["id"] for turn in turns}) == len(turns)


class TestInterleaveInboxEvents:
    """Remembered events sit in the timeline before the first run created after them."""

    @staticmethod
    def _run(minute: int, status: str = RunStatus.SUCCESSFUL):
        from datetime import UTC, datetime, timedelta
        from types import SimpleNamespace

        return SimpleNamespace(
            id=uuid.uuid4(),
            created_at=datetime(2026, 10, 30, 12, tzinfo=UTC) + timedelta(minutes=minute),
            status=status,
        )

    @staticmethod
    def _event(minute: int, kind="mr_merged", payload=None, **fields):
        from datetime import UTC, datetime, timedelta

        from sessions.models import InboxEvent

        defaults = {"mr_merged": {"target_branch": "main", "by_username": "sfr"}}
        return InboxEvent(
            kind=kind,
            payload=payload or defaults[kind],
            wake=False,
            merge_request_iid=9,
            created_at=datetime(2026, 10, 30, 12, tzinfo=UTC) + timedelta(minutes=minute),
            **fields,
        )

    def test_events_land_between_the_runs_they_came_between(self):
        from sessions.transcript import interleave_inbox_events

        first, second = self._run(0), self._run(10)
        turns = [
            {"id": "u1", "role": "user", "run_id": str(first.id)},
            {"id": "a1", "role": "assistant"},
            {"id": "u2", "role": "user", "run_id": str(second.id)},
        ]
        between, after = self._event(5), self._event(20)

        result = interleave_inbox_events(turns, [first, second], [after, between])

        assert [turn["id"] for turn in result] == ["u1", "a1", f"inbox-{between.pk}", "u2", f"inbox-{after.pk}"]
        entry = result[2]
        assert entry == {
            "id": f"inbox-{between.pk}",
            "role": "inbox_event",
            "kind": "mr_merged",
            "summary": "!9 was merged into main by sfr.",
            "reason": "",
            "reason_text": "",
            "failure_label": "",
            "web_url": "",
            "created_at": between.created_at.isoformat(),
        }

    def test_an_event_before_every_run_comes_first(self):
        from sessions.transcript import interleave_inbox_events

        run = self._run(10)
        early = self._event(0)

        result = interleave_inbox_events([{"id": "u1", "role": "user", "run_id": str(run.id)}], [run], [early])

        assert [turn["role"] for turn in result] == ["inbox_event", "user"]

    @pytest.mark.django_db
    def test_events_interleave_with_the_turns_an_expired_checkpoint_restores(self):
        from sessions.transcript import expired_run_turns, interleave_inbox_events

        from tests.unit_tests.sessions.conftest import make_run

        session_id = str(uuid.uuid4())
        first = make_run(session_id=session_id, status=RunStatus.SUCCESSFUL)
        second = make_run(session_id=session_id, status=RunStatus.SUCCESSFUL)
        between = self._event(0)
        between.created_at = first.created_at + (second.created_at - first.created_at) / 2

        turns = expired_run_turns([first, second], [])
        result = interleave_inbox_events(turns, [first, second], [between])

        assert [turn.get("run_id") or turn["role"] for turn in result] == [str(first.id), "inbox_event", str(second.id)]

    def test_no_events_leaves_the_turns_as_they_are(self):
        from sessions.transcript import interleave_inbox_events

        turns = [{"id": "u1", "role": "user"}]

        assert interleave_inbox_events(turns, [], []) is turns

    def test_a_remembered_event_sits_above_the_run_that_took_it(self):
        from sessions.transcript import interleave_inbox_events

        first, second = self._run(-60), self._run(0)
        push = self._event(5, run_id=second.id, state="handled")
        turns = [
            {"id": "u1", "role": "user", "run_id": str(first.id)},
            {"id": "a1", "role": "assistant"},
            {"id": "u2", "role": "user", "run_id": str(second.id)},
            {"id": "a2", "role": "assistant"},
        ]

        result = interleave_inbox_events(turns, [first, second], [push])

        assert [turn["id"] for turn in result] == ["u1", "a1", f"inbox-{push.pk}", "u2", "a2"]

    def test_an_event_a_run_not_started_took_is_left_to_up_next_unless_the_run_shows(self):
        from sessions.transcript import interleave_inbox_events

        first, starting, waiting = self._run(-60), self._run(0, RunStatus.READY), self._run(1, RunStatus.READY)
        hidden = self._event(5, run_id=starting.id, state="taken")
        shown = self._event(6, run_id=waiting.id, state="taken")
        turns = [
            {"id": "u1", "role": "user", "run_id": str(first.id)},
            {"id": "u2", "role": "user", "run_id": str(waiting.id), "pending": True},
        ]

        result = interleave_inbox_events(turns, [first, starting, waiting], [hidden, shown])

        assert [turn["id"] for turn in result] == ["u1", f"inbox-{shown.pk}", "u2"]

    def test_a_failed_event_stays_at_its_arrival(self):
        from sessions.transcript import interleave_inbox_events

        first, second = self._run(10), self._run(20)
        failed = self._event(
            0, kind="mention", run_id=second.id, state="failed", failure="retries_exhausted",
            payload={"body": "@daiv look", "web_url": "https://mr/9#1"},
        )  # fmt: skip
        turns = [
            {"id": "u1", "role": "user", "run_id": str(first.id)},
            {"id": "u2", "role": "user", "run_id": str(second.id)},
        ]

        result = interleave_inbox_events(turns, [first, second], [failed])

        assert [turn["id"] for turn in result] == [f"inbox-{failed.pk}", "u1", "u2"]

    def test_a_quiet_ci_failure_says_why(self):
        from sessions.transcript import inbox_event_entry

        event = self._event(
            0, kind="ci_failed", reason="budget_spent",
            payload={"pipeline_id": 8812, "sha": "abc", "status": "failed", "web_url": "", "failed_jobs": []},
        )  # fmt: skip

        assert inbox_event_entry(event)["reason_text"] == "not fixing: out of attempts"

    def test_a_give_up_says_how_many_attempts_and_which_jobs_fail(self):
        from sessions.transcript import inbox_event_entry

        event = self._event(
            0, kind="ci_failed", reason="budget_spent",
            payload={
                "pipeline_id": 8812, "sha": "abc", "status": "failed", "web_url": "", "failed_jobs": ["tests"],
                "attempts": 3,
            },
        )  # fmt: skip

        assert inbox_event_entry(event)["reason_text"] == "not fixing: stopped after 3 attempts, failing: tests"

    def test_a_reason_given_overrides_the_stored_one(self):
        from sessions.transcript import inbox_event_entry

        event = self._event(0, kind="delegation_finished", payload={"batch_id": "b", "summary": "2 jobs finished."})

        assert inbox_event_entry(event, reason="run_limit")["reason_text"] == "not acting: paused after 3 runs in a row"

    def test_a_failed_event_carries_its_failure_label(self):
        from sessions.transcript import inbox_event_entry

        event = self._event(
            0, kind="mention", state="failed", failure="retries_exhausted",
            payload={"body": "@daiv look", "web_url": "https://mr/9#1"},
        )  # fmt: skip

        assert inbox_event_entry(event)["failure_label"] == "The runs that took it kept failing"


class TestMarkRunOpenings:
    def test_a_run_opens_with_the_events_it_took(self):
        from datetime import UTC, datetime, timedelta

        from sessions.models import InboxEvent
        from sessions.transcript import mark_run_openings

        run_id, other_id = uuid.uuid4(), uuid.uuid4()
        at = datetime(2026, 10, 30, 12, tzinfo=UTC)
        ci = InboxEvent(
            kind="ci_failed", wake=True, run_id=run_id, state="handled", created_at=at + timedelta(minutes=2),
            payload={"pipeline_id": 1, "sha": "abc", "status": "failed", "web_url": "", "failed_jobs": ["lint"]},
        )  # fmt: skip
        chat = InboxEvent(
            kind="chat_message", wake=True, run_id=run_id, state="handled", created_at=at,
            payload={"text": "Fix it", "agui_message_id": "m1"},
        )  # fmt: skip
        turns = [
            {"id": "u1", "role": "user", "run_id": str(run_id)},
            {"id": "a1", "role": "assistant", "run_id": str(run_id)},
            {"id": "u2", "role": "user", "run_id": str(other_id)},
        ]

        mark_run_openings(turns, [ci, chat])

        assert [bubble["id"] for bubble in turns[0]["opening"]] == [f"inbox-{chat.pk}", f"inbox-{ci.pk}"]
        assert "opening" not in turns[1]
        assert "opening" not in turns[2]


@pytest.fixture
def owner(member_user):
    return member_user


@pytest.mark.django_db
def test_delegate_segment_gets_the_legs_current_states_oldest_first(owner):
    coordinator = make_coordinator(owner)
    batch = uuid.uuid4()
    finished = make_leg(
        coordinator,
        batch,
        status=RunStatus.SUCCESSFUL,
        repo_id="acme/a",
        ref="main",
        session_ref="daiv/work-branch",
        merge_request_web_url="http://mr/1",
    )
    running = make_leg(coordinator, batch, status=RunStatus.RUNNING, repo_id="acme/b", finished_at=None)
    turns = delegate_turns(batch)

    mark_delegations(turns, Delegations.load(coordinator.thread_id, owner))

    legs = turns[0]["segments"][0]["legs"]
    assert [leg["state"] for leg in legs] == ["finished", "running"]
    assert legs[0] == {
        "repo_id": "acme/a",
        "ref": "main",
        "state": "finished",
        "merge_request_url": "http://mr/1",
        "session_url": reverse("session_detail", kwargs={"thread_id": finished.session_id}),
        "thread_id": finished.session_id,
        "leg_follow_up": False,
    }
    assert legs[1]["session_url"] == reverse("session_detail", kwargs={"thread_id": running.session_id})


@pytest.mark.django_db
def test_leg_the_viewer_cannot_see_keeps_only_its_repository_and_state(owner, other_user):
    coordinator = make_coordinator(owner)
    batch = uuid.uuid4()
    make_leg(
        coordinator,
        batch,
        status=RunStatus.SUCCESSFUL,
        repo_id="acme/secret",
        ref="release",
        session_ref="daiv/other",
        result_summary="private",
        merge_request_web_url="http://mr/1",
    )
    turns = delegate_turns(batch)

    mark_delegations(turns, Delegations.load(coordinator.thread_id, other_user))

    (leg,) = turns[0]["segments"][0]["legs"]
    assert leg == {
        "repo_id": "acme/secret",
        "ref": "release",
        "state": "finished",
        "merge_request_url": "",
        "session_url": "",
        "thread_id": "",
        "leg_follow_up": False,
    }


@pytest.mark.django_db
def test_two_batches_in_one_transcript_keep_their_own_legs(owner, admin_user, django_assert_num_queries):
    coordinator = make_coordinator(owner)
    first, second = uuid.uuid4(), uuid.uuid4()
    make_leg(coordinator, first, status=RunStatus.RUNNING)
    make_leg(coordinator, first, status=RunStatus.RUNNING)
    make_leg(coordinator, second, status=RunStatus.RUNNING)
    turns = delegate_turns(first, second)
    delegations = Delegations.load(coordinator.thread_id, admin_user)

    with django_assert_num_queries(0):
        mark_delegations(turns, delegations)

    assert [len(segment["legs"]) for segment in turns[0]["segments"]] == [2, 1]


@pytest.mark.django_db
def test_a_batch_belonging_to_another_session_is_left_untouched(owner):
    coordinator, stranger = make_coordinator(owner), make_coordinator(owner)
    batch = uuid.uuid4()
    make_leg(stranger, batch, status=RunStatus.RUNNING)
    turns = delegate_turns(batch)

    mark_delegations(turns, Delegations.load(coordinator.thread_id, owner))

    assert "legs" not in turns[0]["segments"][0]


@pytest.mark.django_db
def test_a_batch_without_runs_is_left_to_the_tool_result(owner):
    coordinator = make_coordinator(owner)
    turns = delegate_turns(uuid.uuid4())

    mark_delegations(turns, Delegations.load(coordinator.thread_id, owner))

    assert "legs" not in turns[0]["segments"][0]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "result", [None, "{not json", '{"error": "nope"}', '{"batch_id": "nope"}', '{"batch_id": null}', "[1]"]
)
def test_a_delegate_result_without_a_batch_id_is_skipped(owner, result):
    coordinator = make_coordinator(owner)
    make_leg(coordinator, uuid.uuid4(), status=RunStatus.RUNNING)
    segment = delegate_segment(uuid.uuid4())
    segment["result"] = result
    turns = [{"role": "assistant", "segments": [segment]}]

    goals = mark_delegations(turns, Delegations.load(coordinator.thread_id, owner))

    assert "legs" not in segment
    assert goals == {}


@pytest.mark.django_db
def test_mark_delegations_returns_the_calls_own_trimmed_goals(owner):
    coordinator = make_coordinator(owner)
    named, blank, unparsable, foreign = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for batch in (named, blank, unparsable):
        make_leg(coordinator, batch, status=RunStatus.RUNNING)
    turns = [
        *delegate_turns(named, goal="  Bump auth  "),
        *delegate_turns(blank, goal=" "),
        *delegate_turns(foreign, goal="Not ours"),
    ]
    broken = delegate_segment(unparsable)
    broken["args"] = "{not json"
    turns.append({"role": "assistant", "segments": [broken]})

    goals = mark_delegations(turns, Delegations.load(coordinator.thread_id, owner))

    assert goals == {named: "Bump auth"}


@pytest.mark.django_db
@pytest.mark.parametrize("trigger", [SessionOrigin.CHAT, SessionOrigin.API_JOB, SessionOrigin.ISSUE_WEBHOOK])
def test_a_provider_failure_marker_names_the_provider(trigger):
    runs = [
        _run(
            "r1",
            trigger_type=trigger,
            status=RunStatus.FAILED,
            error_message="Traceback: raw",
            failure_kind="out_of_credits",
            failure_provider="openrouter",
        )
    ]
    marker = annotate_transcript([_user("h1"), _assistant("a1")], runs)[-1]
    assert (marker["status"], marker["message"]) == ("failed", failure_message("out_of_credits", "openrouter"))
    assert "OpenRouter" in marker["message"]
    assert "silent" not in marker


@pytest.mark.django_db
@pytest.mark.parametrize("trigger", [SessionOrigin.CHAT, SessionOrigin.API_JOB])
def test_a_stopped_run_keeps_the_stopped_marker_despite_a_provider_failure(trigger):
    runs = [
        _run(
            "r1",
            trigger_type=trigger,
            status=RunStatus.FAILED,
            is_cancelled=True,
            failure_kind="out_of_credits",
            failure_provider="openrouter",
        )
    ]
    marker = annotate_transcript([_user("h1"), _assistant("a1")], runs)[-1]
    assert (marker["status"], marker["message"]) == ("aborted", CANCELLED_BY_USER_MESSAGE)


@pytest.mark.django_db
def test_an_unknown_failure_kind_falls_back_to_the_generic_marker():
    runs = [
        _run(
            "r1",
            trigger_type=SessionOrigin.API_JOB,
            status=RunStatus.FAILED,
            failure_kind="from_the_future",
            failure_provider="openrouter",
        )
    ]
    marker = annotate_transcript([_user("h1"), _assistant("a1")], runs)[-1]
    assert (marker["status"], marker["message"]) == ("failed", RUN_FAILED_MESSAGE)
