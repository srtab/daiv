import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

import pytest
from dashboard.schedule_list import NARROW_WIDTH
from dashboard.sidebar import (
    FIRED_WITHIN,
    FIRINGS_PER_SCHEDULE,
    JOBS_LIMIT,
    NEEDS_YOU_LIMIT,
    SCHEDULES_LIMIT,
    SESSIONS_MAX,
    SESSIONS_PAGE,
    NeedsYouGroup,
    ScheduleState,
    Sidebar,
    SidebarLists,
)
from notifications.needs_you import NeedsYou
from sessions.legs import NOT_RUN_CLOSED
from sessions.models import (
    MergeRequestOwnership,
    MergeRequestState,
    RunStatus,
    Session,
    SessionOrigin,
    SessionRepository,
    SessionStatus,
    SessionSubmodule,
)

from schedules.models import Frequency, ScheduledJob
from tests.unit_tests.dashboard.factories import (
    make_failing_schedule,
    make_firing,
    make_job,
    make_run,
    make_schedule,
    make_session,
    make_waiting,
)
from tests.unit_tests.sessions.conftest import grant_access, subscribe

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
FIRED_ONCE_DEC_3 = {
    "frequency": Frequency.ONCE,
    "time": None,
    "is_enabled": False,
    "run_count": 1,
    "run_at": datetime(2026, 12, 2, 14, 0, tzinfo=UTC),
    "last_run_at": datetime(2026, 12, 3, 14, 0, tzinfo=UTC),
}


def _archive(session) -> None:
    Session.objects.filter(pk=session.pk).update(archived_at=timezone.now())


def _fill_page(user, *, count=SESSIONS_PAGE) -> None:
    for minutes_ago in range(count):
        make_session(user, minutes_ago=minutes_ago)


@pytest.mark.django_db
class TestSessionRows:
    def test_lists_own_unscheduled_sessions_newest_first(self, member_user):
        oldest = make_session(member_user, minutes_ago=30)
        newest = make_session(member_user, minutes_ago=10)
        middle = make_session(member_user, minutes_ago=20)

        rows, _ = Sidebar(member_user).session_rows()

        assert [row.thread_id for row in rows] == [newest.thread_id, middle.thread_id, oldest.thread_id]

    def test_leaves_out_scheduled_archived_and_other_peoples(self, member_user, admin_user):
        make_session(member_user, scheduled_job=make_schedule(member_user), origin=SessionOrigin.SCHEDULE)
        archived = make_session(member_user)
        Session.objects.filter(pk=archived.pk).update(archived_at=timezone.now())
        make_session(admin_user)

        rows, has_more = Sidebar(member_user).session_rows()

        assert rows == ()
        assert has_more is False

    def test_admin_lists_only_their_own(self, admin_user, member_user):
        make_session(member_user)
        own = make_session(admin_user)

        rows, _ = Sidebar(admin_user).session_rows()

        assert [row.thread_id for row in rows] == [own.thread_id]

    @pytest.mark.parametrize(("level", "listed"), [("write", True), ("read", False)])
    def test_lists_a_service_account_s_session_a_subscriber_writes(self, member_user, service_account, level, listed):
        rt_session = make_session(service_account)
        grant_access(member_user, rt_session.repo_id, level)
        subscribe(service_account, rt_session.repo_id, member_user)

        rows, _ = Sidebar(member_user).session_rows()

        assert [row.thread_id for row in rows] == ([rt_session.thread_id] if listed else [])

    def test_caps_at_limit_and_reports_more(self, member_user):
        for minutes_ago in range(SESSIONS_PAGE):
            make_session(member_user, minutes_ago=minutes_ago)

        rows, has_more = Sidebar(member_user).session_rows()
        assert (len(rows), has_more) == (8, False)

        make_session(member_user, minutes_ago=99)
        rows, has_more = Sidebar(member_user).session_rows()
        assert (len(rows), has_more) == (8, True)

    def test_status_is_the_latest_runs(self, member_user):
        session = make_session(member_user)
        make_run(session, RunStatus.SUCCESSFUL, minutes_ago=5)
        make_run(session, RunStatus.FAILED, minutes_ago=1)

        (row,), _ = Sidebar(member_user).session_rows()

        assert row.status == RunStatus.FAILED

    def test_session_without_runs_has_blank_status(self, member_user):
        make_session(member_user, title="")

        (row,), _ = Sidebar(member_user).session_rows()

        assert row.status == ""
        assert row.title == ""

    def test_viewed_session_is_marked_active(self, member_user):
        viewed = make_session(member_user, minutes_ago=5)
        make_session(member_user)

        rows, _ = Sidebar(member_user, viewing=viewed.thread_id).session_rows()

        assert [row.active for row in rows] == [False, True]

    def test_viewed_session_outside_the_page_is_appended(self, member_user):
        oldest = make_session(member_user, minutes_ago=99)
        for minutes_ago in range(SESSIONS_PAGE):
            make_session(member_user, minutes_ago=minutes_ago)

        rows, has_more = Sidebar(member_user, viewing=oldest.thread_id).session_rows()

        assert len(rows) == 9
        assert rows[-1].thread_id == oldest.thread_id
        assert rows[-1].active is True
        assert has_more is True

    def test_viewing_someone_elses_session_adds_nothing(self, member_user, admin_user):
        for minutes_ago in range(SESSIONS_PAGE):
            make_session(member_user, minutes_ago=minutes_ago)
        theirs = make_session(admin_user)

        rows, _ = Sidebar(member_user, viewing=theirs.thread_id).session_rows()

        assert len(rows) == 8
        assert not any(row.active for row in rows)

    def test_merge_request_from_the_session(self, member_user):
        session = make_session(member_user)
        Session.objects.filter(pk=session.pk).update(merge_request_iid=7)
        make_run(session, RunStatus.SUCCESSFUL, merge_request_iid=7, merge_request_web_url="https://git/mr/7")

        (row,), _ = Sidebar(member_user).session_rows()

        assert row.merge_request == {"iid": 7, "url": "https://git/mr/7", "state": MergeRequestState.OPEN}

    def test_merge_request_from_an_older_run(self, member_user):
        session = make_session(member_user)
        make_run(
            session, RunStatus.SUCCESSFUL, minutes_ago=5, merge_request_iid=3, merge_request_web_url="https://git/3"
        )
        make_run(session, RunStatus.SUCCESSFUL, minutes_ago=1)

        (row,), _ = Sidebar(member_user).session_rows()

        assert row.merge_request == {"iid": 3, "url": "https://git/3", "state": MergeRequestState.OPEN}

    def test_merge_request_without_url(self, member_user):
        session = make_session(member_user)
        Session.objects.filter(pk=session.pk).update(merge_request_iid=5)

        (row,), _ = Sidebar(member_user).session_rows()

        assert row.merge_request == {"iid": 5, "url": "", "state": MergeRequestState.OPEN}

    def test_merge_request_state_from_ownership(self, member_user):
        session = make_session(member_user)
        Session.objects.filter(pk=session.pk).update(merge_request_iid=7)
        MergeRequestOwnership.objects.create(
            repo_id="daiv/test", merge_request_iid=7, source_branch="fix", merged=True, closed_at=timezone.now()
        )

        (row,), _ = Sidebar(member_user).session_rows()

        assert row.merge_request["state"] == MergeRequestState.MERGED

    def test_no_merge_request(self, member_user):
        make_run(make_session(member_user), RunStatus.SUCCESSFUL)

        (row,), _ = Sidebar(member_user).session_rows()

        assert row.merge_request is None

    @pytest.mark.parametrize(("runnable", "can_archive"), [(True, True), (False, False)])
    def test_can_archive_follows_run_access(self, member_user, runnable, can_archive):
        session = make_session(member_user)
        make_run(session, RunStatus.RUNNING)

        with patch("dashboard.sidebar.runnable_repo_ids", return_value={session.repo_id} if runnable else set()):
            (row,), _ = Sidebar(member_user).session_rows()

        assert row.can_archive is can_archive

    def test_extra_repositories_in_order_without_submodules(self, member_user):
        session = make_session(member_user, repo_id="acme/api")
        SessionRepository.objects.create(session=session, position=2, repo_id="acme/a")
        SessionRepository.objects.create(session=session, position=1, repo_id="acme/b")
        SessionSubmodule.objects.create(
            session=session, root_repo_id="acme/api", parent_repo_id="acme/api", path="lib", repo_id="acme/lib"
        )

        (row,), _ = Sidebar(member_user).session_rows()

        assert (row.repo_id, row.extra_repo_ids) == ("acme/api", ("acme/b", "acme/a"))
        assert row.repositories == "acme/api, acme/b, acme/a"

    @pytest.mark.parametrize(
        ("fields", "failed"),
        [
            ({"status": RunStatus.FAILED}, True),
            ({"status": RunStatus.FAILED, "cancel_requested_at": timezone.now()}, False),
            ({"status": RunStatus.FAILED, "error_message": NOT_RUN_CLOSED}, False),
            ({"status": RunStatus.SUCCESSFUL}, False),
        ],
        ids=["failed", "stopped", "never-ran", "done"],
    )
    def test_failed_is_only_a_run_that_failed_on_its_own(self, member_user, fields, failed):
        make_run(make_session(member_user), **fields)

        (row,), _ = Sidebar(member_user).session_rows()

        assert row.failed is failed

    @pytest.mark.parametrize("count", [3, 9])
    def test_query_count_is_fixed(self, member_user, django_assert_max_num_queries, count):
        for iid in range(1, count + 1):
            session = make_session(member_user, minutes_ago=count * 10 - iid)
            SessionRepository.objects.create(session=session, position=1, repo_id=f"acme/{iid}")
            make_run(session, RunStatus.SUCCESSFUL, merge_request_iid=iid, merge_request_web_url=f"https://git/{iid}")
            jobs = [make_job(session, RunStatus.RUNNING, minutes_ago=minutes_ago) for minutes_ago in range(2)]
        oldest = Session.objects.filter(parent=None).order_by("last_active_at").first()
        viewed_job = Session.objects.filter(parent=oldest).first()

        with django_assert_max_num_queries(7):
            Sidebar(member_user).session_rows()
        for viewed in (oldest, viewed_job, jobs[0]):
            with django_assert_max_num_queries(9):
                Sidebar(member_user, viewing=viewed.thread_id).session_rows()


@pytest.mark.django_db
class TestJobs:
    def test_jobs_leave_the_list_and_fold_under_their_session(self, member_user):
        start = make_session(member_user, minutes_ago=30)
        older = make_job(start, minutes_ago=20)
        newer = make_job(start, minutes_ago=10)

        rows, _ = Sidebar(member_user).session_rows()

        assert [row.thread_id for row in rows] == [start.thread_id]
        assert [job.thread_id for job in rows[0].jobs.rows] == [newer.thread_id, older.thread_id]
        assert rows[0].jobs.starts_open is False

    def test_a_session_without_jobs_has_no_fold(self, member_user):
        make_session(member_user)

        (row,), _ = Sidebar(member_user).session_rows()

        assert row.jobs is None

    def test_archived_and_other_peoples_jobs_do_not_count(self, member_user, admin_user):
        start = make_session(member_user, minutes_ago=30)
        make_job(start, RunStatus.SUCCESSFUL)
        _archive(make_job(start, RunStatus.FAILED))
        make_job(start, RunStatus.FAILED, user=admin_user)

        (row,), _ = Sidebar(member_user).session_rows()

        assert (row.jobs.count, row.jobs.states) == (1, ())

    def test_the_fold_goes_when_its_last_job_is_archived(self, member_user):
        _archive(make_job(make_session(member_user)))

        (row,), _ = Sidebar(member_user).session_rows()

        assert row.jobs is None

    def test_states_are_the_two_worst(self, member_user):
        start = make_session(member_user)
        for status in (
            RunStatus.SUCCESSFUL,
            RunStatus.QUEUED,
            RunStatus.RUNNING,
            RunStatus.WAITING_INPUT,
            RunStatus.FAILED,
        ):
            make_job(start, status)

        (row,), _ = Sidebar(member_user).session_rows()

        assert row.jobs.count == 5
        assert [(state.text, state.tone) for state in row.jobs.states] == [("1 failed", "fail"), ("1 needs input", "")]

    def test_states_past_the_first_two_show_when_the_worse_ones_are_absent(self, member_user):
        start = make_session(member_user)
        for status in (RunStatus.QUEUED, RunStatus.READY, RunStatus.RUNNING, RunStatus.SUCCESSFUL):
            make_job(start, status)

        (row,), _ = Sidebar(member_user).session_rows()

        assert [state.text for state in row.jobs.states] == ["1 running", "2 queued"]

    def test_states_pluralise(self, member_user):
        start = make_session(member_user)
        for status in (RunStatus.FAILED, RunStatus.FAILED, RunStatus.WAITING_INPUT, RunStatus.WAITING_INPUT):
            make_job(start, status)

        (row,), _ = Sidebar(member_user).session_rows()

        assert [state.text for state in row.jobs.states] == ["2 failed", "2 need input"]

    @pytest.mark.parametrize("fields", [{"cancel_requested_at": timezone.now()}, {"error_message": NOT_RUN_CLOSED}])
    def test_a_stopped_or_never_run_job_is_not_failed(self, member_user, fields):
        make_run(make_job(make_session(member_user)), RunStatus.FAILED, **fields)

        (row,), _ = Sidebar(member_user).session_rows()

        assert row.jobs.states == ()
        assert row.jobs.rows[0].failed is False

    def test_a_session_rises_with_its_newest_job(self, member_user):
        start = make_session(member_user, minutes_ago=100)
        for minutes_ago in range(1, SESSIONS_PAGE + 2):
            make_session(member_user, minutes_ago=minutes_ago)
        job = make_job(start)

        rows, has_more = Sidebar(member_user).session_rows()

        assert rows[0].thread_id == start.thread_id
        assert rows[0].last_active_at == job.last_active_at
        assert (len(rows), has_more) == (8, True)

    def test_jobs_of_scheduled_sessions_do_not_crowd_out_a_risen_session(self, member_user):
        start = make_session(member_user, minutes_ago=100)
        for minutes_ago in range(2, SESSIONS_PAGE + 3):
            make_session(member_user, minutes_ago=minutes_ago)
        schedule = make_schedule(member_user)
        for _ in range(30):
            scheduled = make_session(
                member_user, minutes_ago=100, scheduled_job=schedule, origin=SessionOrigin.SCHEDULE
            )
            make_job(scheduled)
        make_job(start, minutes_ago=1)

        rows, _ = Sidebar(member_user).session_rows()

        assert rows[0].thread_id == start.thread_id
        assert len(rows) == 8

    def test_the_fold_lists_ten_and_counts_the_rest(self, member_user):
        start = make_session(member_user)
        for minutes_ago in range(JOBS_LIMIT + 2):
            make_job(start, minutes_ago=minutes_ago)

        (row,), _ = Sidebar(member_user).session_rows()

        assert (row.jobs.count, len(row.jobs.rows), row.jobs.more) == (12, 10, 2)

    def test_jobs_do_not_count_towards_the_page(self, member_user):
        _fill_page(member_user)
        start = Session.objects.first()
        for minutes_ago in range(JOBS_LIMIT + 2):
            make_job(start, minutes_ago=minutes_ago)

        rows, has_more = Sidebar(member_user).session_rows()

        assert (len(rows), has_more) == (8, False)

    def test_job_rows_carry_what_a_session_row_does(self, member_user):
        job = make_job(make_session(member_user), repo_id="acme/web")
        make_run(job, RunStatus.FAILED, merge_request_iid=7, merge_request_web_url="https://git/mr/7")

        (row,), _ = Sidebar(member_user).session_rows()
        (job_row,) = row.jobs.rows

        assert (job_row.repo_id, job_row.failed, job_row.can_archive) == ("acme/web", True, True)
        assert job_row.merge_request == {"iid": 7, "url": "https://git/mr/7", "state": MergeRequestState.OPEN}
        assert job_row.jobs is None


@pytest.mark.django_db
class TestViewedJob:
    def _start_with_jobs(self, user, count, **fields):
        start = make_session(user, **fields)
        return start, [make_job(start, minutes_ago=200 + minutes_ago) for minutes_ago in range(count)]

    def test_opens_its_fold(self, member_user):
        _, jobs = self._start_with_jobs(member_user, 5)

        (row,), _ = Sidebar(member_user, viewing=jobs[2].thread_id).session_rows()

        assert row.active is False
        assert row.jobs.starts_open is True
        assert [job.active for job in row.jobs.rows] == [False, False, True, False, False]

    def test_past_the_tenth_is_listed_after_the_first_ten(self, member_user):
        _, jobs = self._start_with_jobs(member_user, 12)

        (row,), _ = Sidebar(member_user, viewing=jobs[11].thread_id).session_rows()

        assert [job.thread_id for job in row.jobs.rows] == [job.thread_id for job in [*jobs[:10], jobs[11]]]
        assert row.jobs.rows[-1].active is True
        assert row.jobs.more == 1

    def test_brings_in_its_session_from_further_down(self, member_user):
        _fill_page(member_user, count=SESSIONS_PAGE + 2)
        start, jobs = self._start_with_jobs(member_user, 3, minutes_ago=300)

        rows, has_more = Sidebar(member_user, viewing=jobs[0].thread_id).session_rows()

        assert (len(rows), has_more) == (9, True)
        assert rows[-1].thread_id == start.thread_id
        assert [job.active for job in rows[-1].jobs.rows] == [True, False, False]

    @pytest.mark.parametrize("start_is", ["archived", "scheduled", "someone_elses"])
    def test_without_a_listed_session_gets_its_own_row(self, member_user, admin_user, start_is):
        start = make_session(
            admin_user if start_is == "someone_elses" else member_user,
            scheduled_job=make_schedule(member_user) if start_is == "scheduled" else None,
        )
        if start_is == "archived":
            _archive(start)
        job = make_job(start, user=member_user, minutes_ago=99)
        _fill_page(member_user)

        unseen, _ = Sidebar(member_user).session_rows()
        rows, _ = Sidebar(member_user, viewing=job.thread_id).session_rows()

        assert job.thread_id not in {row.thread_id for row in unseen}
        assert len(rows) == 9
        assert (rows[-1].thread_id, rows[-1].active, rows[-1].jobs) == (job.thread_id, True, None)

    def test_without_a_listed_session_takes_no_place_on_the_page(self, member_user):
        start = make_session(member_user, title="Archived")
        _archive(start)
        job = make_job(start)
        for number in range(SESSIONS_PAGE):
            make_session(member_user, title=f"Session {number}", minutes_ago=number + 1)

        rows, has_more = Sidebar(member_user, viewing=job.thread_id).session_rows()

        assert [row.title for row in rows[:-1]] == [f"Session {number}" for number in range(SESSIONS_PAGE)]
        assert (rows[-1].thread_id, has_more) == (job.thread_id, False)

    def test_archived_adds_nothing(self, member_user):
        start, (job,) = self._start_with_jobs(member_user, 1, minutes_ago=300)
        _archive(job)
        _fill_page(member_user)

        rows, _ = Sidebar(member_user, viewing=job.thread_id).session_rows()

        assert start.thread_id not in {row.thread_id for row in rows}
        assert not any(row.active for row in rows)


@pytest.mark.django_db
class TestShowsRepositories:
    def _lists(self, user) -> SidebarLists:
        return Sidebar(user).lists()

    def test_one_repository_everywhere_does_not(self, member_user):
        make_job(make_session(member_user))
        make_session(member_user)

        assert self._lists(member_user).shows_repositories is False

    def test_a_session_elsewhere_does(self, member_user):
        make_session(member_user)
        make_session(member_user, repo_id="acme/web")

        assert self._lists(member_user).shows_repositories is True

    def test_an_extra_repository_does(self, member_user):
        SessionRepository.objects.create(session=make_session(member_user), position=1, repo_id="acme/web")

        assert self._lists(member_user).shows_repositories is True

    def test_a_job_elsewhere_past_the_tenth_does(self, member_user):
        start = make_session(member_user)
        for minutes_ago in range(JOBS_LIMIT):
            make_job(start, minutes_ago=minutes_ago)
        assert self._lists(member_user).shows_repositories is False

        make_job(start, minutes_ago=99, repo_id="acme/web")
        assert self._lists(member_user).shows_repositories is True

    def test_a_jobs_extra_repository_does(self, member_user):
        job = make_job(make_session(member_user))
        SessionRepository.objects.create(session=job, position=1, repo_id="acme/web")

        assert self._lists(member_user).shows_repositories is True

    def test_nothing_listed_does_not(self, member_user):
        assert self._lists(member_user).shows_repositories is False


@pytest.mark.django_db
class TestScheduleRows:
    def test_lists_owned_and_subscribed_enabled_schedules(self, member_user, admin_user):
        make_schedule(member_user, name="Own")
        make_schedule(admin_user, name="Subscribed").subscribers.add(member_user)
        make_schedule(admin_user, name="Theirs")

        assert {row.name for row in Sidebar(member_user).schedule_rows()} == {"Own", "Subscribed"}

    def test_schedule_with_several_subscribers_is_listed_once(self, member_user, admin_user):
        shared = make_schedule(member_user)
        shared.subscribers.add(admin_user, member_user)

        assert [row.pk for row in Sidebar(member_user).schedule_rows()] == [shared.pk]

    def test_admin_lists_only_their_own(self, admin_user, member_user):
        make_schedule(member_user, name="Member's")
        make_schedule(admin_user, name="Admin's")

        assert [row.name for row in Sidebar(admin_user).schedule_rows()] == ["Admin's"]

    @pytest.mark.parametrize(
        ("fired_days_ago", "listed"), [(FIRED_WITHIN.days - 1, True), (FIRED_WITHIN.days + 1, False), (None, False)]
    )
    def test_disabled_schedule_shows_for_14_days_after_firing(self, member_user, fired_days_ago, listed):
        last_run_at = None if fired_days_ago is None else timezone.now() - timedelta(days=fired_days_ago)
        make_schedule(member_user, is_enabled=False, last_run_at=last_run_at)

        assert bool(Sidebar(member_user).schedule_rows()) is listed

    def test_orders_next_run_first_then_most_recently_fired(self, member_user):
        now = timezone.now()
        make_schedule(member_user, name="A", next_run_at=now + timedelta(hours=6))
        make_schedule(member_user, name="B", next_run_at=now + timedelta(hours=1))
        make_schedule(member_user, name="C", is_enabled=False, last_run_at=now - timedelta(days=1))
        make_schedule(member_user, name="D", is_enabled=False, last_run_at=now - timedelta(days=2))

        assert [row.name for row in Sidebar(member_user).schedule_rows()] == ["B", "A", "C", "D"]

    def test_caps_at_ten(self, member_user):
        for index in range(SCHEDULES_LIMIT + 1):
            make_schedule(member_user, name=f"S{index}")

        assert len(Sidebar(member_user).schedule_rows()) == SCHEDULES_LIMIT

    def test_all_runs_filters_the_sessions_page_by_schedule(self, member_user):
        schedule = make_schedule(member_user)

        (row,) = Sidebar(member_user).schedule_rows()

        assert row.all_runs_url == reverse("session_list") + f"?schedule={schedule.pk}"

    def test_one_firing_per_batch_with_repo_count(self, member_user):
        schedule = make_schedule(member_user)
        batch_id, _ = make_firing(schedule, RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL)

        ((firing,),) = [row.firings for row in Sidebar(member_user).schedule_rows()]

        assert firing.batch_id == str(batch_id)
        assert firing.repo_count == 3
        assert firing.url == reverse("session_list") + f"?batch={batch_id}"

    def test_single_session_firing_links_the_session(self, member_user):
        _, (session,) = make_firing(make_schedule(member_user), RunStatus.SUCCESSFUL)

        ((firing,),) = [row.firings for row in Sidebar(member_user).schedule_rows()]

        assert firing.repo_count == 1
        assert firing.url == reverse("session_detail", kwargs={"thread_id": session.thread_id})

    def test_a_session_with_two_runs_of_one_firing_counts_once(self, member_user):
        batch_id, (session,) = make_firing(make_schedule(member_user), RunStatus.FAILED, minutes_ago=20)
        make_run(session, RunStatus.SUCCESSFUL, minutes_ago=10, batch_id=batch_id)

        ((firing,),) = [row.firings for row in Sidebar(member_user).schedule_rows()]

        assert firing.repo_count == 1
        assert firing.url == reverse("session_detail", kwargs={"thread_id": session.thread_id})

    def test_firing_status_is_the_worst(self, member_user):
        schedule = make_schedule(member_user)
        make_firing(schedule, RunStatus.SUCCESSFUL, RunStatus.RUNNING, RunStatus.FAILED, minutes_ago=60)
        make_firing(schedule, RunStatus.SUCCESSFUL, RunStatus.RUNNING, minutes_ago=10)

        (row,) = Sidebar(member_user).schedule_rows()

        assert [firing.status for firing in row.firings] == [RunStatus.RUNNING, RunStatus.FAILED]

    def test_a_stopped_firing_says_so_and_leaves_its_schedule_quiet(self, member_user):
        schedule = make_schedule(member_user)
        _, sessions = make_firing(schedule, RunStatus.FAILED, RunStatus.SUCCESSFUL)
        sessions[0].runs.update(cancel_requested_at=timezone.now())

        (row,) = Sidebar(member_user).schedule_rows()

        assert [firing.status for firing in row.firings] == [SessionStatus.STOPPED]
        assert (row.state, row.starts_open) == (None, False)

    def test_later_chat_run_does_not_make_a_second_firing(self, member_user):
        _, (session,) = make_firing(make_schedule(member_user), RunStatus.SUCCESSFUL, minutes_ago=30)
        api_batch = uuid.uuid4()
        make_run(session, RunStatus.SUCCESSFUL, minutes_ago=20, trigger_type=SessionOrigin.API_JOB, batch_id=api_batch)
        make_run(session, RunStatus.RUNNING, minutes_ago=10, trigger_type=SessionOrigin.CHAT)

        ((firing,),) = [row.firings for row in Sidebar(member_user).schedule_rows()]

        assert firing.status == RunStatus.RUNNING

    def test_keeps_three_newest_firings(self, member_user):
        schedule = make_schedule(member_user)
        sessions = [make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=m)[1][0] for m in (50, 40, 30, 20, 10)]

        (row,) = Sidebar(member_user).schedule_rows()

        newest = reversed(sessions[-FIRINGS_PER_SCHEDULE:])
        assert [firing.url for firing in row.firings] == [
            reverse("session_detail", kwargs={"thread_id": session.thread_id}) for session in newest
        ]

    def test_archived_sessions_leave_a_schedule_without_firings(self, member_user):
        _, (session,) = make_firing(make_schedule(member_user), RunStatus.FAILED)
        Session.objects.filter(pk=session.pk).update(archived_at=timezone.now())

        (row,) = Sidebar(member_user).schedule_rows()

        assert row.firings == ()
        assert row.state is None
        assert row.starts_open is False

    @pytest.mark.parametrize(
        ("latest", "starts_open"),
        [
            (RunStatus.FAILED, True),
            (RunStatus.WAITING_INPUT, True),
            (RunStatus.RUNNING, False),
            (RunStatus.SUCCESSFUL, False),
        ],
    )
    def test_starts_open_on_failed_or_waiting_latest_firing(self, member_user, latest, starts_open):
        schedule = make_schedule(member_user)
        make_firing(schedule, RunStatus.FAILED, minutes_ago=60)
        make_firing(schedule, latest, minutes_ago=10)

        (row,) = Sidebar(member_user).schedule_rows()

        assert row.starts_open is starts_open

    def test_viewed_scheduled_session_opens_its_schedule(self, member_user):
        schedule = make_schedule(member_user)
        _, (viewed,) = make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=50)
        for minutes_ago in (40, 30, 20, 10):
            make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=minutes_ago)

        (row,) = Sidebar(member_user, viewing=viewed.thread_id).schedule_rows()

        assert row.starts_open is True
        assert [firing.active for firing in row.firings] == [False, False, False, True]

    def test_viewed_session_among_the_newest_is_not_added_twice(self, member_user):
        schedule = make_schedule(member_user)
        for minutes_ago in (40, 30, 20):
            make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=minutes_ago)
        _, (viewed,) = make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=10)

        (row,) = Sidebar(member_user, viewing=viewed.thread_id).schedule_rows()

        assert [firing.active for firing in row.firings] == [True, False, False]

    @pytest.mark.parametrize(
        ("fields", "latest", "state"),
        [
            ({"failing_since": NOW}, RunStatus.RUNNING, ScheduleState("Can't run", tone="fail")),
            (
                {"frequency": Frequency.ONCE, "is_enabled": False, "failing_since": NOW, "last_run_at": NOW},
                None,
                ScheduleState("Can't run", tone="fail"),
            ),
            ({}, RunStatus.RUNNING, ScheduleState("Running", status=RunStatus.RUNNING)),
            ({}, RunStatus.WAITING_INPUT, ScheduleState("Needs input", status=RunStatus.WAITING_INPUT)),
            (
                {"is_enabled": False, "last_run_at": NOW},
                RunStatus.FAILED,
                ScheduleState("Failed", status=RunStatus.FAILED),
            ),
            ({"is_enabled": False, "last_run_at": NOW}, RunStatus.SUCCESSFUL, ScheduleState("Paused")),
            (
                {"is_enabled": False, "last_run_at": NOW, "failing_since": NOW},
                RunStatus.SUCCESSFUL,
                ScheduleState("Paused"),
            ),
            (FIRED_ONCE_DEC_3, RunStatus.SUCCESSFUL, ScheduleState("Ran Dec 3")),
            (FIRED_ONCE_DEC_3, None, ScheduleState("Ran Dec 3")),
            (FIRED_ONCE_DEC_3, RunStatus.FAILED, ScheduleState("Failed", status=RunStatus.FAILED)),
            ({}, RunStatus.SUCCESSFUL, None),
            ({}, RunStatus.QUEUED, None),
            ({}, None, None),
        ],
        ids=[
            "cant-run-while-running",
            "cant-run-one-off",
            "running",
            "needs-input",
            "paused-and-failed",
            "paused",
            "paused-while-it-could-not-run",
            "ran-well",
            "ran-and-archived",
            "ran-and-failed",
            "done",
            "queued",
            "never-ran",
        ],
    )
    def test_the_right_side_says_the_first_that_applies(self, member_user, fields, latest, state):
        schedule = make_schedule(member_user, **fields)
        if latest:
            make_firing(schedule, latest)

        (row,) = Sidebar(member_user, now=NOW).schedule_rows()

        assert row.state == state

    @pytest.mark.parametrize(
        ("who", "opens"), [("owner", "schedule"), ("admin who follows it", "schedule"), ("follower", "runs")]
    )
    def test_the_name_opens_what_the_person_may_open(self, member_user, admin_user, who, opens):
        owner, viewer = {
            "owner": (member_user, member_user),
            "admin who follows it": (member_user, admin_user),
            "follower": (admin_user, member_user),
        }[who]
        schedule = make_schedule(owner)
        schedule.subscribers.add(viewer)

        (row,) = Sidebar(viewer).schedule_rows()

        assert row.url == (reverse("schedule_detail", args=[schedule.pk]) if opens == "schedule" else row.all_runs_url)
        assert ScheduledJob.objects.by_owner(viewer).filter(pk=schedule.pk).exists() is (opens == "schedule")

    def test_the_viewed_schedule_is_active_and_stays_as_open_as_it_was(self, member_user):
        viewed, other = make_schedule(member_user), make_schedule(member_user)

        rows = Sidebar(member_user, viewing_schedule=viewed.pk).schedule_rows()

        assert {row.pk: row.active for row in rows} == {viewed.pk: True, other.pk: False}
        assert not any(row.starts_open for row in rows)

    def test_reads_only_each_schedules_newest_sessions(self, member_user, mocker):
        mocker.patch("dashboard.sidebar.NEWEST_SESSIONS", 2)
        schedule = make_schedule(member_user)
        for minutes_ago in (40, 30, 20, 10):
            make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=minutes_ago)

        (row,) = Sidebar(member_user).schedule_rows()

        assert len(row.firings) == 2

    def test_a_firing_cut_by_the_newest_sessions_is_read_whole(self, member_user, mocker):
        mocker.patch("dashboard.sidebar.NEWEST_SESSIONS", 3)
        schedule = make_schedule(member_user)
        earlier, later = uuid.uuid4(), uuid.uuid4()
        for minutes_ago, batch_id in ((40, earlier), (30, later), (20, earlier), (10, later)):
            session = make_session(
                member_user, minutes_ago=minutes_ago, scheduled_job=schedule, origin=SessionOrigin.SCHEDULE
            )
            make_run(session, RunStatus.SUCCESSFUL, minutes_ago=minutes_ago, batch_id=batch_id)

        (row,) = Sidebar(member_user).schedule_rows()

        assert [(firing.batch_id, firing.repo_count) for firing in row.firings] == [(str(later), 2), (str(earlier), 2)]

    def test_viewed_firing_past_the_newest_sessions_shows_whole(self, member_user, django_assert_max_num_queries):
        schedule = make_schedule(member_user)
        statuses = [RunStatus.SUCCESSFUL] * NARROW_WIDTH
        _, (viewed, *_) = make_firing(schedule, *statuses, minutes_ago=40)
        for minutes_ago in (30, 20, 10):
            make_firing(schedule, *statuses, minutes_ago=minutes_ago)

        with django_assert_max_num_queries(4):
            (row,) = Sidebar(member_user, viewing=viewed.thread_id).schedule_rows()

        assert [firing.repo_count for firing in row.firings] == [NARROW_WIDTH] * (FIRINGS_PER_SCHEDULE + 1)
        assert [firing.active for firing in row.firings] == [False, False, False, True]

    def test_a_wide_schedule_shows_its_newest_firings_whole(self, member_user, mocker):
        mocker.patch("dashboard.schedule_list.NARROW_WIDTH", 2)
        mocker.patch("dashboard.sidebar.NEWEST_SESSIONS", FIRINGS_PER_SCHEDULE * 2)
        mocker.patch("dashboard.sidebar.NEWEST_WIDE_SESSIONS", FIRINGS_PER_SCHEDULE * 5)
        schedule = make_schedule(member_user, repos=_repos(5))
        for minutes_ago in (40, 30, 20, 10):
            make_firing(schedule, *[RunStatus.SUCCESSFUL] * 5, minutes_ago=minutes_ago)

        (row,) = Sidebar(member_user).schedule_rows()

        assert [firing.repo_count for firing in row.firings] == [5] * FIRINGS_PER_SCHEDULE

    @pytest.mark.parametrize("limit", ["20", "100"])
    def test_a_schedule_reads_as_many_sessions_as_its_width_takes_whatever_the_limit(
        self, member_user, mocker, monkeypatch, limit
    ):
        mocker.patch("dashboard.sidebar.NEWEST_SESSIONS", 4)
        mocker.patch("dashboard.sidebar.NEWEST_WIDE_SESSIONS", 6)
        monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", limit)
        windows, cutoffs = {}, {}
        for width, window in ((2, 4), (NARROW_WIDTH, 4), (NARROW_WIDTH + 1, 6)):
            schedule = make_schedule(member_user, name=f"{width} repos", repos=_repos(width))
            newest_first = [
                make_session(
                    member_user, minutes_ago=minutes_ago, scheduled_job=schedule, origin=SessionOrigin.SCHEDULE
                )
                for minutes_ago in range(1, 9)
            ]
            windows[schedule.pk], cutoffs[schedule.pk] = window, newest_first[window - 1].created_at

        rows = {row["pk"]: row["newest_sessions_since"] for row in Sidebar(member_user)._schedules()}

        assert rows == cutoffs
        read = {
            pk: Session.objects.filter(scheduled_job=pk, created_at__gte=since).count() for pk, since in rows.items()
        }
        assert read == windows

    @pytest.mark.parametrize("count", [3, SCHEDULES_LIMIT])
    def test_query_count_is_fixed(self, member_user, admin_user, django_assert_max_num_queries, count):
        states = ({}, {"failing_since": NOW}, {"is_enabled": False, "last_run_at": timezone.now()})
        for index in range(count):
            schedule = make_schedule(admin_user if index % 2 else member_user, name=f"S{index}", **states[index % 3])
            schedule.subscribers.add(member_user)
            for minutes_ago in range(FIRINGS_PER_SCHEDULE + 1):
                _, sessions = make_firing(schedule, RunStatus.FAILED, RunStatus.SUCCESSFUL, minutes_ago=minutes_ago)

        for viewing in ({}, {"viewing": sessions[0].thread_id}, {"viewing_schedule": schedule.pk}):
            with django_assert_max_num_queries(4):
                rows = Sidebar(member_user, **viewing).schedule_rows()
            assert len(rows) == count

    def test_sidebar_lists_combines_both(self, member_user):
        own = make_session(member_user)
        schedule = make_schedule(member_user)

        lists = Sidebar(member_user).lists()

        assert isinstance(lists, SidebarLists)
        assert [row.thread_id for row in lists.sessions] == [own.thread_id]
        assert lists.has_more is False
        assert [row.pk for row in lists.schedules] == [schedule.pk]

    @pytest.mark.parametrize(
        ("asked", "limit"), [(1, SESSIONS_PAGE), (SESSIONS_PAGE * 2, SESSIONS_PAGE * 2), (9999, SESSIONS_MAX)]
    )
    def test_sidebar_lists_clamps_the_limit(self, member_user, asked, limit):
        assert Sidebar(member_user).lists(limit=asked).limit == limit


def _repos(count: int) -> list[dict]:
    return [{"repo_id": f"daiv/r{i}", "ref": ""} for i in range(count)]


def _with_needs_you(user, **options) -> SidebarLists:
    return Sidebar(user, needs_you=NeedsYou(user).items(), **options).lists()


def _thread_ids(rows) -> list[str]:
    return [row.thread_id for row in rows]


@pytest.mark.django_db
class TestNeedsYouGroup:
    def test_holds_the_first_three_in_the_order_needs_you_gives_them(self, member_user):
        failures = [make_waiting(member_user, status=RunStatus.FAILED, minutes_ago=ago) for ago in (1, 2, 3)]
        questions = [make_waiting(member_user, minutes_ago=ago) for ago in (10, 20)]

        group = _with_needs_you(member_user).needs_you

        assert (len(group.rows), group.total, group.more, group.failed) == (NEEDS_YOU_LIMIT, 5, 2, False)
        shown = [session.thread_id for session in (*questions, failures[0])]
        assert [row.item.thread_id for row in group.rows] == _thread_ids(row.session for row in group.rows) == shown

    def test_three_leave_no_more_and_none_leave_it_empty(self, member_user):
        assert _with_needs_you(member_user).needs_you == NeedsYouGroup()

        for _ in range(NEEDS_YOU_LIMIT):
            make_waiting(member_user)

        group = _with_needs_you(member_user).needs_you
        assert (len(group.rows), group.more) == (3, 0)

    def test_shown_sessions_leave_sessions_which_fills_its_page_with_the_fourth_and_others(self, member_user):
        waiting = [make_waiting(member_user, minutes_ago=ago) for ago in range(4)]
        others = [make_session(member_user, minutes_ago=10 + ago) for ago in range(9)]

        lists = _with_needs_you(member_user)

        assert _thread_ids(row.session for row in lists.needs_you.rows) == _thread_ids(waiting[:3])
        assert _thread_ids(lists.sessions) == _thread_ids([waiting[3], *others[:7]])
        assert lists.has_more is True

    def test_a_shown_session_lifted_by_a_job_stays_out_of_sessions(self, member_user):
        start = make_waiting(member_user, minutes_ago=200)
        make_job(start)
        _fill_page(member_user, count=SESSIONS_PAGE + 2)

        lists = _with_needs_you(member_user)

        assert start.thread_id not in _thread_ids(lists.sessions)
        assert len(lists.sessions) == SESSIONS_PAGE

    def test_a_waiting_session_keeps_its_jobs_and_its_rights(self, member_user):
        start = make_waiting(member_user, repo_id="acme/api")
        for status in (RunStatus.FAILED, RunStatus.SUCCESSFUL):
            make_job(start, status, repo_id="acme/web")

        with patch("dashboard.sidebar.runnable_repo_ids", return_value={"acme/api"}):
            (row,) = _with_needs_you(member_user).needs_you.rows

        assert (row.session.jobs.count, [state.text for state in row.session.jobs.states]) == (2, ["1 failed"])
        assert row.session.can_archive is True
        assert [job.can_archive for job in row.session.jobs.rows] == [False, False]

    def test_a_viewed_item_is_marked_in_the_group_and_not_listed_again(self, member_user):
        viewed = make_waiting(member_user)
        make_session(member_user)

        lists = _with_needs_you(member_user, viewing=viewed.thread_id)

        (row,) = lists.needs_you.rows
        assert (row.active, row.session.active) == (True, True)
        assert viewed.thread_id not in _thread_ids(lists.sessions)
        assert not any(session.active for session in lists.sessions)

    def test_a_viewed_job_is_marked_in_its_fold_under_the_item(self, member_user):
        start = make_waiting(member_user)
        viewed, _ = make_job(start), make_job(start)
        make_session(member_user)

        lists = _with_needs_you(member_user, viewing=viewed.thread_id)

        (row,) = lists.needs_you.rows
        assert (row.active, row.session.jobs.starts_open) == (False, True)
        assert sorted(job.active for job in row.session.jobs.rows) == [False, True]
        assert [session.active for session in lists.sessions] == [False]

    def test_a_schedules_waiting_session_has_its_row_and_its_run_stays_under_scheduled(self, member_user):
        _, (session,) = make_firing(make_schedule(member_user), RunStatus.FAILED)

        lists = _with_needs_you(member_user, viewing=session.thread_id)

        (row,) = lists.needs_you.rows
        assert (row.session.thread_id, row.active) == (session.thread_id, True)
        assert lists.sessions == ()
        (schedule,) = lists.schedules
        (firing,) = schedule.firings
        assert firing.url == reverse("session_detail", args=[session.thread_id])
        assert firing.active is True

    def test_a_service_accounts_session_an_admin_hears_has_its_row(self, admin_user, service_account):
        session = make_waiting(service_account, status=RunStatus.FAILED)

        lists = _with_needs_you(admin_user)

        (row,) = lists.needs_you.rows
        assert (row.session.thread_id, row.item.as_admin) == (session.thread_id, True)
        assert lists.sessions == ()

    def test_an_item_about_no_session_has_none(self, member_user):
        make_failing_schedule(member_user)

        (row,) = _with_needs_you(member_user, viewing="").needs_you.rows

        assert (row.item.outcome.key, row.session, row.active) == ("cant-run", None, False)

    def test_an_item_whose_session_left_since_keeps_its_place(self, member_user):
        session = make_waiting(member_user)
        (item,) = NeedsYou(member_user).items()
        session.delete()

        group = Sidebar(member_user, needs_you=[item]).lists().needs_you

        (row,) = group.rows
        assert (row.item, row.session, group.total) == (item, None, 1)

    def test_a_repository_only_the_group_holds_brings_no_lines_to_sessions(self, member_user):
        make_waiting(member_user, repo_id="acme/web")
        make_session(member_user)

        assert _with_needs_you(member_user).shows_repositories is False

    def test_an_unreadable_needs_you_leaves_the_lists(self, member_user):
        session = make_waiting(member_user)
        schedule = make_schedule(member_user)

        lists = Sidebar(member_user, needs_you=None).lists()

        assert lists.needs_you == NeedsYouGroup(failed=True)
        assert lists.failed is False
        assert _thread_ids(lists.sessions) == [session.thread_id]
        assert [row.pk for row in lists.schedules] == [schedule.pk]

    @pytest.mark.parametrize("count", [1, 12])
    def test_query_count_is_fixed(self, member_user, django_assert_max_num_queries, count):
        for number in range(count):
            session = make_waiting(member_user, minutes_ago=number, repo_id=f"acme/{number}")
            SessionRepository.objects.create(session=session, position=1, repo_id="acme/shared")
            for _ in range(2):
                job = make_job(session, RunStatus.RUNNING)
        _, (run_session,) = make_firing(make_schedule(member_user), RunStatus.FAILED)
        items = NeedsYou(member_user).items()

        with django_assert_max_num_queries(11):
            Sidebar(member_user, needs_you=items).lists()
        for viewed in (session, job, run_session):
            with django_assert_max_num_queries(13):
                Sidebar(member_user, viewing=viewed.thread_id, needs_you=items).lists()


@pytest.mark.django_db
class TestMarksARow:
    """Whether a row stands for the viewed session, so that no heading has to."""

    @pytest.mark.parametrize("viewed", ["session", "job", "waiting", "waiting_job", "firing"])
    def test_wherever_the_viewed_session_is_listed(self, member_user, viewed):
        session, waiting = make_session(member_user), make_waiting(member_user)
        _, (firing,) = make_firing(make_schedule(member_user), RunStatus.SUCCESSFUL)
        shown = {
            "session": session,
            "job": make_job(session),
            "waiting": waiting,
            "waiting_job": make_job(waiting),
            "firing": firing,
        }[viewed]

        assert _with_needs_you(member_user, viewing=shown.thread_id).marks_a_row is True

    def test_the_viewed_schedule(self, member_user):
        viewed, unlisted = make_schedule(member_user), make_schedule(member_user, is_enabled=False)

        assert Sidebar(member_user, viewing_schedule=viewed.pk).lists().marks_a_row is True
        assert Sidebar(member_user, viewing_schedule=unlisted.pk).lists().marks_a_row is False

    def test_an_item_whose_row_could_not_be_read(self, member_user):
        session = make_waiting(member_user)

        lists = Sidebar(member_user, viewing=session.thread_id, needs_you=NeedsYou(member_user).items())

        assert lists.lists_unreadable().marks_a_row is True

    def test_not_when_nothing_listed_is_viewed(self, member_user, admin_user):
        make_job(make_session(member_user))
        make_waiting(member_user)
        make_firing(make_schedule(member_user), RunStatus.SUCCESSFUL)
        theirs = make_session(admin_user)

        assert _with_needs_you(member_user).marks_a_row is False
        assert _with_needs_you(member_user, viewing=theirs.thread_id).marks_a_row is False


class TestNextLimit:
    @pytest.mark.parametrize(
        ("limit", "next_limit"),
        [
            (SESSIONS_PAGE, SESSIONS_PAGE * 2),
            (SESSIONS_MAX - SESSIONS_PAGE, SESSIONS_MAX),
            (SESSIONS_MAX - 1, SESSIONS_MAX),
            (SESSIONS_MAX, None),
        ],
    )
    def test_steps_a_page_and_stops_at_the_cap(self, limit, next_limit):
        assert SidebarLists(limit=limit).next_limit == next_limit
