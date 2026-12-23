from datetime import UTC, datetime, timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

import pytest
from dashboard.schedule_list import _RANK, COUNT_PHRASES, NARROW_WIDTH, STRIP_LENGTH, ScheduleBoard, ScheduleCounts
from notifications.choices import EnvelopeStatus
from notifications.models import RunEnvelope
from sessions.models import RunStatus, Session, SessionOrigin

from schedules.models import DispatchError, Frequency
from tests.unit_tests.dashboard.factories import make_firing, make_run, make_schedule, make_session

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


def _classify(session, status, summary=""):
    RunEnvelope.objects.create(run=session.runs.get(), status=status, summary=summary)


def _rows(user, *, now=None):
    board = ScheduleBoard(user, now=now)
    return board.rows(list(board.queryset()))


def _row(user, schedule, *, now=None):
    return next(row for row in _rows(user, now=now) if row.schedule.pk == schedule.pk)


def _firings(row):
    return [firing for firing in row.firings if firing is not None]


@pytest.mark.django_db
class TestFirings:
    def test_a_firing_takes_its_worst_run(self, member_user):
        schedule = make_schedule(member_user)
        _, sessions = make_firing(schedule, RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL)
        for session, status in zip(
            sessions, (EnvelopeStatus.ALL_CLEAR, EnvelopeStatus.FOUND_ISSUES, EnvelopeStatus.FAILED), strict=True
        ):
            _classify(session, status)

        [firing] = _firings(_row(member_user, schedule))

        assert firing.outcome.key == "failed"
        assert [(outcome.key, n) for outcome, n in firing.breakdown] == [
            ("failed", 1),
            ("found-issues", 1),
            ("all-clear", 1),
        ]
        assert firing.url == reverse("session_list") + f"?batch={firing.batch_id}&archived=all"

    def test_an_active_run_makes_the_firing_running(self, member_user):
        schedule = make_schedule(member_user)
        make_firing(schedule, RunStatus.RUNNING, RunStatus.FAILED)

        [firing] = _firings(_row(member_user, schedule))

        assert firing.outcome.key == "running"

    @pytest.mark.parametrize(
        ("status", "key"),
        [
            (RunStatus.SUCCESSFUL, "done"),
            (RunStatus.FAILED, "failed"),
            (RunStatus.WAITING_INPUT, "needs-input"),
            (RunStatus.QUEUED, "running"),
        ],
    )
    def test_unclassified_runs_fall_back_to_run_status(self, member_user, status, key):
        schedule = make_schedule(member_user)
        make_firing(schedule, status)

        [firing] = _firings(_row(member_user, schedule))

        assert firing.outcome.key == key

    @pytest.mark.parametrize("classified", [True, False])
    def test_a_stopped_run_reads_stopped_whatever_its_classification(self, member_user, classified):
        schedule = make_schedule(member_user)
        _, [session] = make_firing(schedule, RunStatus.FAILED)
        session.runs.update(cancel_requested_at=timezone.now())
        if classified:
            _classify(session, EnvelopeStatus.FAILED)

        row = _row(member_user, schedule)

        assert _firings(row)[0].outcome.key == "stopped"
        assert row.strip_label == "Last 1 run: 1 stopped"

    def test_stopped_ranks_between_what_needs_someone_and_done(self, member_user):
        schedule = make_schedule(member_user)
        _, sessions = make_firing(schedule, RunStatus.FAILED, RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL)
        sessions[0].runs.update(cancel_requested_at=timezone.now())
        _classify(sessions[1], EnvelopeStatus.NEEDS_ATTENTION)

        [firing] = _firings(_row(member_user, schedule))

        assert [outcome.key for outcome, _count in firing.breakdown] == ["needs-attention", "stopped", "done"]

    def test_done_ranks_worse_than_all_clear(self, member_user):
        schedule = make_schedule(member_user)
        _, sessions = make_firing(schedule, RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL)
        _classify(sessions[0], EnvelopeStatus.ALL_CLEAR)

        [firing] = _firings(_row(member_user, schedule))

        assert firing.outcome.key == "done"

    def test_one_run_links_to_its_session(self, member_user):
        schedule = make_schedule(member_user)
        _, [session] = make_firing(schedule, RunStatus.SUCCESSFUL)
        _classify(session, EnvelopeStatus.ALL_CLEAR, "No new issues.")

        [firing] = _firings(_row(member_user, schedule))

        assert firing.url == reverse("session_detail", kwargs={"thread_id": session.thread_id})
        assert firing.runs[0].summary == "No new issues."
        assert firing.runs[0].repo_id == "daiv/test"

    def test_strip_keeps_the_newest_fourteen_oldest_first(self, member_user):
        schedule = make_schedule(member_user)
        batches = [make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=60 * i)[0] for i in range(16)]

        row = _row(member_user, schedule)

        assert len(row.firings) == STRIP_LENGTH
        assert [firing.batch_id for firing in row.firings] == [str(batch) for batch in reversed(batches[:14])]
        assert [firing.fired_at for firing in row.firings] == sorted(firing.fired_at for firing in row.firings)

    def test_short_history_is_padded_on_the_left(self, member_user):
        schedule = make_schedule(member_user)
        make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=60)
        make_firing(schedule, RunStatus.SUCCESSFUL)

        row = _row(member_user, schedule)

        assert len(row.firings) == STRIP_LENGTH
        assert all(firing is None for firing in row.firings[:12])
        assert all(firing is not None for firing in row.firings[12:])

    def test_chat_runs_on_a_scheduled_session_are_left_out(self, member_user):
        schedule = make_schedule(member_user)
        _, [session] = make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=10)
        make_run(session, RunStatus.RUNNING, trigger_type=SessionOrigin.CHAT)

        row = _row(member_user, schedule)

        assert [firing.outcome.key for firing in _firings(row)] == ["done"]
        assert row.state != "running"

    def test_a_firing_cut_by_the_session_bound_is_read_whole(self, member_user, monkeypatch):
        monkeypatch.setattr("dashboard.schedule_list._NEWEST_SESSIONS", 2)
        schedule = make_schedule(member_user)
        batch_id, _ = make_firing(schedule, RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL)
        straggler = make_session(member_user, minutes_ago=120, scheduled_job=schedule, origin=SessionOrigin.SCHEDULE)
        make_run(straggler, RunStatus.FAILED, minutes_ago=120, batch_id=batch_id)

        [firing] = _firings(_row(member_user, schedule))

        assert len(firing.runs) == 3
        assert firing.outcome.key == "failed"

    def test_a_wide_schedule_shows_its_newest_firings_whole(self, member_user, monkeypatch):
        monkeypatch.setattr("dashboard.schedule_list.NARROW_WIDTH", 2)
        monkeypatch.setattr("dashboard.schedule_list._NEWEST_SESSIONS", STRIP_LENGTH * 2)
        monkeypatch.setattr("dashboard.schedule_list._NEWEST_WIDE_SESSIONS", STRIP_LENGTH * 3)
        repos = [{"repo_id": f"daiv/r{i}", "ref": ""} for i in range(3)]
        schedule = make_schedule(member_user, repos=repos)
        for minutes_ago in range(STRIP_LENGTH + 1, 0, -1):
            make_firing(schedule, *[RunStatus.SUCCESSFUL] * 3, minutes_ago=minutes_ago)

        firings = _firings(_row(member_user, schedule))

        assert [len(firing.runs) for firing in firings] == [3] * STRIP_LENGTH

    @pytest.mark.parametrize("limit", ["20", "100"])
    def test_a_schedule_reads_as_many_sessions_as_its_width_takes_whatever_the_limit(
        self, member_user, monkeypatch, limit
    ):
        monkeypatch.setattr("dashboard.schedule_list._NEWEST_SESSIONS", 4)
        monkeypatch.setattr("dashboard.schedule_list._NEWEST_WIDE_SESSIONS", 6)
        monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", limit)
        windows, cutoffs = {}, {}
        for width, window in ((2, 4), (NARROW_WIDTH, 4), (NARROW_WIDTH + 1, 6)):
            repos = [{"repo_id": f"daiv/r{i}", "ref": ""} for i in range(width)]
            schedule = make_schedule(member_user, name=f"{width} repos", repos=repos)
            newest_first = [
                make_session(
                    member_user, minutes_ago=minutes_ago, scheduled_job=schedule, origin=SessionOrigin.SCHEDULE
                )
                for minutes_ago in range(1, 9)
            ]
            windows[schedule.pk], cutoffs[schedule.pk] = window, newest_first[window - 1].created_at

        rows = {schedule.pk: schedule.strip_since for schedule in ScheduleBoard(member_user).queryset()}

        assert rows == cutoffs
        read = {
            pk: Session.objects.filter(scheduled_job=pk, created_at__gte=since).count() for pk, since in rows.items()
        }
        assert read == windows

    def test_legacy_runs_without_a_batch_are_their_own_firings(self, member_user):
        schedule = make_schedule(member_user)
        for minutes_ago in (60, 0):
            session = make_session(
                member_user, minutes_ago=minutes_ago, scheduled_job=schedule, origin=SessionOrigin.SCHEDULE
            )
            make_run(session, RunStatus.SUCCESSFUL, minutes_ago=minutes_ago)

        assert len(_firings(_row(member_user, schedule))) == 2

    def test_sessions_the_viewer_cannot_see_are_left_out(self, member_user, admin_user):
        schedule = make_schedule(member_user)
        session = make_session(admin_user, scheduled_job=schedule, origin=SessionOrigin.SCHEDULE)
        make_run(session, RunStatus.SUCCESSFUL, batch_id="7f2b3e0c-6a4d-4c58-9a51-2f1f3b8f1d10")

        assert _firings(_row(member_user, schedule)) == []
        assert len(_firings(_row(admin_user, schedule))) == 1

    def test_query_count_does_not_grow_with_rows(self, member_user, admin_user):
        def read():
            board = ScheduleBoard(member_user)
            board.counts()
            return board.rows(list(board.queryset()))

        schedule = make_schedule(member_user)
        make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=60)
        make_firing(schedule, RunStatus.FAILED)
        read()
        with CaptureQueriesContext(connection) as few:
            read()

        for n in range(4):
            schedule = make_schedule(member_user, name=f"Schedule {n}")
            schedule.subscribers.add(admin_user)
            for minutes_ago in (120, 60, 0):
                _, sessions = make_firing(schedule, RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL, minutes_ago=minutes_ago)
                _classify(sessions[0], EnvelopeStatus.FOUND_ISSUES, "Two issues.")
        with CaptureQueriesContext(connection) as many:
            rows = read()

        assert len(rows) == 5
        assert len(many) == len(few)


@pytest.mark.django_db
class TestStates:
    @pytest.mark.parametrize(
        ("fields", "state", "slot_text"),
        [
            ({"next_run_at": NOW + timedelta(minutes=42, seconds=30)}, "active", "in 42 m"),
            ({"next_run_at": NOW + timedelta(hours=2, minutes=14, seconds=30)}, "active", "in 2 h 14 m"),
            ({"next_run_at": NOW + timedelta(days=6, hours=23, minutes=5)}, "active", "in 6 d 23 h"),
            ({"next_run_at": NOW - timedelta(minutes=3)}, "active", "due now"),
            ({"is_enabled": False}, "paused", "Paused"),
            ({"failing_since": NOW}, "failing", "Can't run"),
            (
                {"frequency": Frequency.ONCE, "is_enabled": False, "failing_since": NOW, "run_count": 0},
                "failing",
                "Can't run",
            ),
            (
                {
                    "frequency": Frequency.ONCE,
                    "is_enabled": False,
                    "run_count": 1,
                    "last_run_at": datetime(2026, 12, 3, 14, 0, tzinfo=UTC),
                },
                "fired",
                "Ran Dec 3",
            ),
        ],
        ids=["minutes", "hours", "days", "overdue", "paused", "failing", "failed-one-off", "fired"],
    )
    def test_state_and_slot(self, member_user, fields, state, slot_text):
        schedule = make_schedule(member_user, **fields)

        row = _row(member_user, schedule, now=NOW)

        assert (row.state, row.slot_text) == (state, slot_text)

    def test_running_schedule(self, member_user):
        schedule = make_schedule(member_user, next_run_at=NOW + timedelta(hours=1))
        make_firing(schedule, RunStatus.RUNNING)

        row = _row(member_user, schedule, now=NOW)

        assert (row.state, row.slot_text) == ("running", "Running")

    def test_slot_title(self, member_user):
        active = make_schedule(member_user, name="active", next_run_at=NOW)
        failing = make_schedule(member_user, name="failing")
        failing.record_dispatch_failure(DispatchError.UNEXPECTED, at=NOW)
        failing.save()

        assert _row(member_user, active, now=NOW).slot_title == "Next run Mon, Dec 7, 09:00"
        assert _row(member_user, failing, now=NOW).slot_title == failing.dispatch_error_message

    def test_a_portuguese_slot_title_writes_the_next_run_day_first(self, member_user):
        active = make_schedule(member_user, name="active", next_run_at=NOW)

        with translation.override("pt"):
            assert _row(member_user, active, now=NOW).slot_title.endswith(", 07/12, 09:00")

    def test_strip_label(self, member_user):
        schedule = make_schedule(member_user)
        make_firing(schedule, RunStatus.FAILED, minutes_ago=60)
        _, [session] = make_firing(schedule, RunStatus.SUCCESSFUL)
        _classify(session, EnvelopeStatus.ALL_CLEAR)
        idle = make_schedule(member_user, name="idle")

        assert _row(member_user, schedule).strip_label == "Last 2 runs: 1 failed, 1 all clear"
        assert _row(member_user, idle).strip_label == "No runs yet"

    def test_every_strip_outcome_has_a_count_phrase(self):
        assert set(COUNT_PHRASES) == set(_RANK)

    def test_strip_label_pluralises_each_count(self, member_user):
        schedule = make_schedule(member_user)
        make_firing(schedule, RunStatus.WAITING_INPUT, minutes_ago=60)
        make_firing(schedule, RunStatus.WAITING_INPUT)

        assert _row(member_user, schedule).strip_label == "Last 2 runs: 2 need input"


@pytest.fixture
def six_schedules(member_user):
    """One schedule in each state, created out of display order so ``-created`` alone can't pass."""
    fired = make_schedule(member_user, name="fired", frequency=Frequency.ONCE, is_enabled=False, run_count=1)
    paused = make_schedule(member_user, name="paused", is_enabled=False)
    later = make_schedule(member_user, name="active-later", next_run_at=NOW + timedelta(days=1))
    sooner = make_schedule(member_user, name="active-sooner", next_run_at=NOW + timedelta(hours=1))
    running = make_schedule(member_user, name="running", next_run_at=NOW + timedelta(days=2))
    make_firing(running, RunStatus.RUNNING)
    failing = make_schedule(member_user, name="failing", failing_since=NOW, next_run_at=NOW)
    return [failing, running, sooner, later, paused, fired]


@pytest.mark.django_db
class TestOrderAndCounts:
    def test_order(self, member_user, six_schedules):
        names = [schedule.name for schedule in ScheduleBoard(member_user, now=NOW).queryset()]

        assert names == [schedule.name for schedule in six_schedules]

    def test_counts(self, member_user, six_schedules):
        assert ScheduleBoard(member_user, now=NOW).counts() == ScheduleCounts(
            total=6, running=1, active=3, failing=1, paused=1, finished=1
        )

    def test_every_schedule_is_counted_in_one_state(self, member_user, six_schedules):
        make_schedule(member_user, name="failed-one-off", frequency=Frequency.ONCE, run_count=1, failing_since=NOW)
        make_schedule(member_user, name="fired-still-on", frequency=Frequency.ONCE, run_count=1)

        counts = ScheduleBoard(member_user, now=NOW).counts()

        assert counts.active + counts.failing + counts.paused + counts.finished == counts.total == 8

    def test_the_summary_counts_finished_schedules(self, member_client, six_schedules):
        page = member_client.get(reverse("schedule_list")).content.decode()

        assert "1 finished" in page

    def test_failing_and_fired_win_over_running_in_state_and_order(self, member_user):
        fired = make_schedule(member_user, name="fired", frequency=Frequency.ONCE, is_enabled=False, run_count=1)
        running = make_schedule(member_user, name="running", next_run_at=NOW + timedelta(hours=1))
        failing = make_schedule(member_user, name="failing", failing_since=NOW)
        for schedule in (fired, running, failing):
            make_firing(schedule, RunStatus.RUNNING)

        rows = _rows(member_user, now=NOW)

        assert [(row.schedule.name, row.state) for row in rows] == [
            ("failing", "failing"),
            ("running", "running"),
            ("fired", "fired"),
        ]

    def test_counts_cover_only_the_viewers_schedules(self, member_user, admin_user):
        make_schedule(member_user)
        make_schedule(admin_user, name="Admin's")

        assert ScheduleBoard(member_user).counts().total == 1
        assert ScheduleBoard(admin_user).counts().total == 2
