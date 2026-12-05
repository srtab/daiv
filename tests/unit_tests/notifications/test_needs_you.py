import uuid
from datetime import datetime, time, timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

import pytest
from notifications.choices import EnvelopeStatus
from notifications.models import RunEnvelope
from notifications.needs_you import NeedsYou
from sessions.models import EventKind, QuietReason, Run, RunStatus, Session, SessionOrigin

from tests.unit_tests.sessions.inbox.conftest import make_event, make_leg_session


def _local_noon(days_ago: int) -> datetime:
    return timezone.make_aware(datetime.combine(timezone.localdate() - timedelta(days=days_ago), time(12)))


def _session(user, origin, *, status=RunStatus.SUCCESSFUL, envelope=None, days_ago=0, **session_fields) -> Session:
    at = _local_noon(days_ago)
    session = Session.objects.create(
        thread_id=str(uuid.uuid4()), origin=origin, repo_id="daiv/test", user=user, title="Task", **session_fields
    )
    run = Run.objects.create(session=session, status=status, trigger_type=origin, repo_id="daiv/test", user=user)
    Run.objects.filter(pk=run.pk).update(created_at=at, finished_at=at)
    Session.objects.filter(pk=session.pk).update(last_active_at=at)
    if envelope is not None:
        RunEnvelope.objects.create(run=run, status=envelope)
    return session


@pytest.mark.django_db
class TestCount:
    def test_count_matches_the_items(self, member_user):
        _session(member_user, SessionOrigin.CHAT, status=RunStatus.WAITING_INPUT)
        _session(member_user, SessionOrigin.UI_JOB, status=RunStatus.FAILED)
        _session(member_user, SessionOrigin.UI_JOB, envelope=EnvelopeStatus.FOUND_ISSUES)

        assert NeedsYou(member_user).count() == len(NeedsYou(member_user).items()) == 3

    def test_items_are_not_capped(self, member_user):
        for days_ago in range(10):
            _session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED, days_ago=days_ago)

        assert len(NeedsYou(member_user).items()) == 10

    def test_count_takes_a_fixed_number_of_queries(self, member_user):
        _session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        with CaptureQueriesContext(connection) as one:
            NeedsYou(member_user).count()
        for _ in range(5):
            _session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        with CaptureQueriesContext(connection) as six:
            NeedsYou(member_user).count()

        assert len(six) == len(one) <= 4

    @pytest.mark.parametrize("read", [NeedsYou.count, NeedsYou.items])
    def test_your_runs_are_read_once(self, member_user, read):
        _session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        with CaptureQueriesContext(connection) as queries:
            read(NeedsYou(member_user))

        # ``started_by`` matches linked platform accounts, so every query that reads the user's runs names that table.
        assert sum("socialaccount" in query["sql"] for query in queries) == 1


def _pause(session):
    return make_event(session, EventKind.CI_FAILED, wake=False, reason=QuietReason.RUN_LIMIT)


@pytest.mark.django_db
class TestRule:
    @pytest.mark.parametrize("origin", [SessionOrigin.UI_JOB, SessionOrigin.API_JOB, SessionOrigin.MCP_JOB])
    def test_findings_from_a_job_you_started_count(self, member_user, origin):
        _session(member_user, origin, envelope=EnvelopeStatus.FOUND_ISSUES)

        assert [i.outcome.key for i in NeedsYou(member_user).items()] == ["found-issues"]

    @pytest.mark.parametrize(
        "origin",
        [
            SessionOrigin.SCHEDULE,
            SessionOrigin.MR_WEBHOOK,
            SessionOrigin.ISSUE_WEBHOOK,
            SessionOrigin.PIPELINE_WEBHOOK,
            SessionOrigin.DELEGATED_JOB,
            SessionOrigin.DELEGATION_RESUME,
        ],
    )
    def test_findings_from_automation_do_not_count(self, member_user, origin):
        _session(member_user, origin, envelope=EnvelopeStatus.NEEDS_ATTENTION)

        assert NeedsYou(member_user).items() == []
        assert NeedsYou(member_user).count() == 0

    def test_a_failed_scheduled_run_still_counts(self, member_user):
        _session(member_user, SessionOrigin.SCHEDULE, status=RunStatus.FAILED)

        assert [i.outcome.key for i in NeedsYou(member_user).items()] == ["failed"]

    def test_a_delegated_leg_never_counts(self, member_user):
        leg = make_leg_session(member_user, status=RunStatus.FAILED)

        assert leg.parent_id is not None
        assert all(leg.pk not in item.url for item in NeedsYou(member_user).items())
        assert NeedsYou(member_user).count() == 0

    def test_a_paused_session_counts_until_a_person_runs_it(self, member_user):
        session = _session(member_user, SessionOrigin.PIPELINE_WEBHOOK, days_ago=1)
        event = _pause(session)

        (item,) = NeedsYou(member_user).items()

        assert item.outcome.key == "paused"
        assert item.url == reverse("session_detail", kwargs={"thread_id": session.pk})
        assert item.at == event.created_at
        assert NeedsYou(member_user).count() == 1
        Run.objects.create(
            session=session,
            status=RunStatus.RUNNING,
            trigger_type=SessionOrigin.CHAT,
            repo_id=session.repo_id,
            user=member_user,
        )
        assert NeedsYou(member_user).items() == []
        assert NeedsYou(member_user).count() == 0

    def test_a_block_before_the_last_person_run_is_not_a_pause(self, member_user):
        session = _session(member_user, SessionOrigin.CHAT, days_ago=0)
        _pause(session)
        Run.objects.filter(session=session).update(created_at=timezone.now())

        assert NeedsYou(member_user).items() == []

    def test_a_paused_session_whose_run_needs_you_shows_once(self, member_user):
        session = _session(member_user, SessionOrigin.UI_JOB, status=RunStatus.FAILED, days_ago=1)
        _pause(session)

        assert [i.outcome.key for i in NeedsYou(member_user).items()] == ["failed"]
        assert NeedsYou(member_user).count() == 1

    def test_paused_ranks_with_failures_after_questions(self, member_user):
        _pause(_session(member_user, SessionOrigin.PIPELINE_WEBHOOK, days_ago=1))
        _session(member_user, SessionOrigin.CHAT, status=RunStatus.WAITING_INPUT)
        _session(member_user, SessionOrigin.UI_JOB, envelope=EnvelopeStatus.FOUND_ISSUES)

        assert [i.outcome.key for i in NeedsYou(member_user).items()] == ["needs-input", "paused", "found-issues"]

    def test_someone_elses_paused_session_is_not_yours(self, member_user, admin_user):
        _pause(_session(admin_user, SessionOrigin.PIPELINE_WEBHOOK, days_ago=1))

        assert NeedsYou(member_user).count() == 0

    def test_an_archived_paused_session_does_not_count(self, member_user):
        _pause(_session(member_user, SessionOrigin.PIPELINE_WEBHOOK, days_ago=1, archived_at=timezone.now()))

        assert NeedsYou(member_user).count() == 0
