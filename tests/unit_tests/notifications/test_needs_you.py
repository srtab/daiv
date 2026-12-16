import uuid
from datetime import datetime, time, timedelta

from django.db import OperationalError, connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

import pytest
from dashboard.service_accounts import ServiceAccountPage
from notifications.choices import EnvelopeStatus
from notifications.models import RunAudience, RunEnvelope
from notifications.needs_you import NeedsYou, NeedsYouItem
from notifications.outcomes import ENVELOPE_OUTCOMES, KEY_EXPIRED, KEY_EXPIRING
from sessions.inbox.merge_request_jobs import NOT_STARTED_ACCESS_DENIED, NOT_STARTED_CLOSED, NOT_STARTED_MERGED
from sessions.models import EventKind, QuietReason, Run, RunStatus, Session, SessionOrigin

from accounts.models import APIKey, Role, User
from codebase.base import GitPlatform
from codebase.models import RepositoryAccess, ServiceAccountRepository
from schedules.models import DispatchError, ScheduledJob
from tests.unit_tests.sessions.conftest import grant_access, grant_read_access, subscribe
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

    @pytest.mark.parametrize(
        ("error_message", "listed"),
        [(NOT_STARTED_MERGED, 0), (NOT_STARTED_CLOSED, 0), (NOT_STARTED_ACCESS_DENIED, 1), ("boom", 1)],
    )
    def test_a_job_whose_merge_request_ended_before_it_started_is_no_failure(self, member_user, error_message, listed):
        session = _session(member_user, SessionOrigin.API_JOB, status=RunStatus.FAILED)
        session.runs.update(error_message=error_message)

        assert NeedsYou(member_user).count() == len(NeedsYou(member_user).items()) == listed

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


def _request(user):
    request = RequestFactory().get("/")
    request.user = user
    return request


@pytest.mark.django_db
class TestOfRequest:
    def test_reads_once_for_everything_on_the_page(self, member_user, mocker):
        _session(member_user, SessionOrigin.CHAT, status=RunStatus.FAILED)
        request = _request(member_user)
        items = mocker.spy(NeedsYou, "items")

        first, second = NeedsYou.of_request(request), NeedsYou.of_request(request)

        assert [item.outcome.key for item in first] == ["failed"]
        assert second is first
        assert items.call_count == 1

    def test_nothing_waiting_is_not_read_again(self, member_user, mocker):
        request = _request(member_user)
        items = mocker.spy(NeedsYou, "items")

        assert NeedsYou.of_request(request) == NeedsYou.of_request(request) == []
        assert items.call_count == 1

    def test_a_failed_read_raises_each_time_and_is_tried_and_logged_once(self, member_user, mocker, caplog):
        request = _request(member_user)
        items = mocker.patch.object(NeedsYou, "items", side_effect=OperationalError("gone"))

        with caplog.at_level("ERROR", logger="daiv.notifications"):
            for _ in range(2):
                with pytest.raises(OperationalError):
                    NeedsYou.of_request(request)

        assert items.call_count == 1
        assert [record.levelname for record in caplog.records] == ["ERROR"]


def _pause(session):
    return make_event(session, EventKind.CI_FAILED, wake=False, reason=QuietReason.RUN_LIMIT)


@pytest.mark.django_db
class TestThreadId:
    def test_items_about_a_session_carry_it(self, member_user):
        waiting = _session(member_user, SessionOrigin.CHAT, status=RunStatus.WAITING_INPUT)
        paused = _session(member_user, SessionOrigin.PIPELINE_WEBHOOK)
        _pause(paused)

        assert [item.thread_id for item in NeedsYou(member_user).items()] == [waiting.thread_id, paused.thread_id]

    def test_schedule_account_and_key_items_carry_none(self, admins, service_account):
        TestServiceAccountSchedules()._failing(service_account)
        TestServiceAccountCantRun._failing(service_account)
        _key(service_account, expires_at=timezone.now() + timedelta(days=3))

        assert [(item.outcome.key, item.thread_id) for item in NeedsYou(admins[0]).items()] == [
            ("cant-run", ""),
            ("cant-run", ""),
            ("key-expiring", ""),
        ]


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


def _rt_session(service_account, *, status=RunStatus.WAITING_INPUT, audience=None, **fields) -> Session:
    """RT's session whose newest run has ``status``; ``audience`` stores rows ``(user, fallback)``."""
    session = _session(service_account, SessionOrigin.API_JOB, status=status, **fields)
    run = session.runs.get()
    for user, fallback in audience or ():
        RunAudience.objects.create(run=run, user=user, fallback=fallback)
    return session


def _heard(user) -> list[tuple[str, str | None, bool]]:
    return [(item.outcome.key, item.account and item.account.name, item.as_admin) for item in NeedsYou(user).items()]


@pytest.mark.django_db
class TestServiceAccountRuns:
    def test_its_stored_audience_hears_it_as_admins(self, admins, member_user, service_account):
        admin, dora = admins
        _rt_session(service_account, status=RunStatus.FAILED, audience=[(admin, True), (dora, True)])

        assert _heard(admin) == _heard(dora) == [("failed", "RT", True)]
        assert NeedsYou(admin).count() == 1
        assert _heard(member_user) == []
        assert _heard(service_account) == []

    def test_a_subscriber_hears_it_not_as_an_admin_and_no_admin_does(self, admins, member_user, service_account):
        admin, dora = admins
        session = _rt_session(service_account, status=RunStatus.FAILED, audience=[(member_user, False)])
        grant_read_access(member_user, session.repo_id)

        assert _heard(member_user) == [("failed", "RT", False)]
        assert _heard(admin) == _heard(dora) == []

    def test_a_run_ended_with_no_audience_stored_reaches_every_active_admin(self, admins, member_user, service_account):
        admin, dora = admins
        _rt_session(service_account, status=RunStatus.FAILED)

        assert _heard(admin) == _heard(dora) == [("failed", "RT", True)]
        assert _heard(member_user) == []
        assert NeedsYou(service_account).count() == 0

    def test_an_unended_run_with_no_audience_is_listed_to_no_one(self, admins, service_account):
        _rt_session(service_account, status=RunStatus.RUNNING)
        RunEnvelope.objects.create(run=Run.objects.get(), status=EnvelopeStatus.FOUND_ISSUES)

        assert NeedsYou(admins[0]).count() == 0

    def test_an_admin_promoted_after_it_ended_does_not_hear_it(self, admins, member_user, service_account):
        admin, _ = admins
        _rt_session(service_account, status=RunStatus.FAILED, audience=[(admin, True)])
        User.objects.filter(pk=member_user.pk).update(role=Role.ADMIN)

        assert NeedsYou(User.objects.get(pk=member_user.pk)).count() == 0

    def test_a_demoted_member_hears_it_while_they_can_view_the_session(self, admins, member_user, service_account):
        admin, dora = admins
        session = _rt_session(service_account, status=RunStatus.FAILED, audience=[(member_user, True)])

        assert NeedsYou(member_user).count() == 0
        assert _heard(dora) == _heard(admin) == []
        grant_read_access(member_user, session.repo_id)
        assert _heard(member_user) == [("failed", "RT", True)]
        assert _heard(dora) == []

    def test_a_muted_run_still_needs_its_audience(self, admins, service_account):
        session = _rt_session(service_account, status=RunStatus.FAILED, audience=[(admins[0], True)])
        Run.objects.filter(session=session).update(muted=True)

        assert _heard(admins[0]) == [("failed", "RT", True)]

    def test_a_newer_run_in_the_session_takes_it_off(self, admins, service_account):
        admin, dora = admins
        session = _rt_session(service_account, audience=[(admin, True), (dora, True)], days_ago=1)
        Run.objects.create(
            session=session,
            status=RunStatus.RUNNING,
            trigger_type=SessionOrigin.CHAT,
            repo_id=session.repo_id,
            user=admin,
        )

        assert NeedsYou(admin).count() == NeedsYou(dora).count() == 0

    def test_a_subscriber_s_answer_takes_it_off_for_every_subscriber(self, member_user, service_account):
        bruno = User.objects.create_user(username="bruno", email="bruno@test.com", password="x")  # noqa: S106
        session = _rt_session(service_account, audience=[(member_user, False), (bruno, False)], days_ago=1)
        for subscriber in (member_user, bruno):
            grant_read_access(subscriber, session.repo_id)
        subscribe(service_account, session.repo_id, member_user, bruno)
        assert NeedsYou(member_user).count() == NeedsYou(bruno).count() == 1

        Run.objects.create(
            session=session,
            status=RunStatus.RUNNING,
            trigger_type=SessionOrigin.CHAT,
            repo_id=session.repo_id,
            user=member_user,
        )

        assert NeedsYou(member_user).count() == NeedsYou(bruno).count() == 0

    def test_the_account_running_its_prompt_again_takes_the_failure_off(self, admins, service_account):
        admin, _ = admins
        failed = _rt_session(service_account, status=RunStatus.FAILED, audience=[(admin, True)], days_ago=1)
        Run.objects.filter(session=failed).update(prompt="Fix the build")
        retry = _rt_session(service_account, status=RunStatus.RUNNING)
        Run.objects.filter(session=retry).update(prompt="Fix the build")

        assert NeedsYou(admin).count() == 0

    def test_a_persons_run_is_not_marked(self, admins, service_account):
        admin, _ = admins
        _session(admin, SessionOrigin.CHAT, status=RunStatus.FAILED)

        assert _heard(admin) == [("failed", None, False)]


@pytest.mark.django_db
class TestServiceAccountQuestions:
    """Carla and Bruno, stored as subscribers of RT's waiting question, hold it while they subscribe."""

    @pytest.fixture
    def carla(self, db) -> User:
        return User.objects.create_user(username="carla", email="carla@test.com")

    @pytest.fixture
    def bruno(self, db) -> User:
        return User.objects.create_user(username="bruno", email="bruno@test.com")

    @staticmethod
    def _ask(service_account, *people, **fields) -> Session:
        session = _rt_session(service_account, audience=[(person, False) for person in people], **fields)
        for person in people:
            grant_access(person, session.repo_id, "read")
        subscribe(service_account, session.repo_id, *people)
        return session

    @staticmethod
    def _change_account(person, **fields) -> None:
        User.objects.filter(pk=person.pk).update(**fields)
        person.refresh_from_db()

    AS_HOLDER = [("needs-input", "RT", False)]
    AS_ADMIN = [("needs-input", "RT", True)]

    def test_its_subscribers_hold_it_and_no_admin_does(self, admins, carla, bruno, service_account, platform):
        self._ask(service_account, carla, bruno)

        assert _heard(carla) == _heard(bruno) == self.AS_HOLDER
        assert [NeedsYou(user).count() for user in (carla, bruno, *admins)] == [1, 1, 0, 0]

    @pytest.mark.parametrize("change", ["unlisted", "unsubscribed", "deactivated"])
    def test_losing_its_last_holder_gives_it_to_every_active_admin(
        self, admins, carla, service_account, platform, change
    ):
        session = self._ask(service_account, carla)
        match change:
            case "unlisted":
                ServiceAccountRepository.objects.remove(service_account, session.repo_id)
            case "unsubscribed":
                ServiceAccountRepository.objects.get().unsubscribe(carla.pk)
            case "deactivated":
                self._change_account(carla, is_active=False)

        assert _heard(carla) == []
        assert _heard(admins[0]) == _heard(admins[1]) == self.AS_ADMIN
        assert [NeedsYou(user).count() for user in (carla, *admins)] == [0, 1, 1]
        assert NeedsYou(User.objects.get(username="eli")).count() == 0

    def test_deleting_its_last_holder_gives_it_to_every_active_admin(self, admins, carla, service_account):
        self._ask(service_account, carla)

        carla.delete()

        assert _heard(admins[0]) == _heard(admins[1]) == self.AS_ADMIN

    def test_losing_one_of_two_holders_leaves_it_with_the_other(self, admins, carla, bruno, service_account, platform):
        self._ask(service_account, carla, bruno)

        ServiceAccountRepository.objects.get().unsubscribe(carla.pk)

        assert _heard(carla) == []
        assert _heard(bruno) == self.AS_HOLDER
        assert _heard(admins[0]) == _heard(admins[1]) == []

    @pytest.mark.parametrize("kept", ["another-repository", "another-account", "the-other-platform"])
    def test_a_subscription_to_anything_else_keeps_no_hold_on_it(self, admins, carla, service_account, platform, kept):
        session = self._ask(service_account, carla)
        asked_row = ServiceAccountRepository.objects.get()
        match kept:
            case "another-repository":
                subscribe(service_account, "acme/web-shop", carla)
            case "another-account":
                subscribe(User.objects.create_service_account("Jira sync"), session.repo_id, carla)
            case "the-other-platform":
                other = GitPlatform.GITHUB if platform == GitPlatform.GITLAB else GitPlatform.GITLAB
                ServiceAccountRepository.objects.create(
                    service_account=service_account, provider=other.value, repo_id=session.repo_id
                ).subscribers.add(carla)

        asked_row.unsubscribe(carla.pk)

        assert _heard(carla) == []
        assert _heard(admins[0]) == _heard(admins[1]) == self.AS_ADMIN

    def test_a_holder_subscribed_again_takes_it_back_from_the_admins(self, admins, carla, service_account, platform):
        session = self._ask(service_account, carla)
        ServiceAccountRepository.objects.remove(service_account, session.repo_id)

        subscribe(service_account, session.repo_id, carla)

        assert _heard(carla) == self.AS_HOLDER
        assert _heard(admins[0]) == _heard(admins[1]) == []

    def test_a_holder_active_again_takes_it_back_from_the_admins(self, admins, carla, service_account):
        self._ask(service_account, carla)
        self._change_account(carla, is_active=False)
        assert NeedsYou(admins[0]).count() == 1

        self._change_account(carla, is_active=True)

        assert _heard(carla) == self.AS_HOLDER
        assert NeedsYou(admins[0]).count() == 0

    def test_a_holder_who_lost_read_access_moves_it_to_no_one(self, admins, carla, bruno, service_account):
        self._ask(service_account, carla, bruno)

        RepositoryAccess.objects.filter(username="carla").delete()

        assert _heard(carla) == []
        assert _heard(bruno) == self.AS_HOLDER
        assert _heard(admins[0]) == _heard(admins[1]) == []

    def test_its_only_holder_losing_read_access_leaves_it_listed_to_no_one(self, admins, carla, service_account):
        self._ask(service_account, carla)

        RepositoryAccess.objects.filter(username="carla").delete()

        assert _heard(carla) == _heard(admins[0]) == _heard(admins[1]) == []

    def test_an_admin_promoted_after_it_reached_the_admins_holds_it_too(self, admins, carla, service_account):
        _rt_session(service_account, audience=[(admin, True) for admin in admins])
        assert _heard(carla) == []

        self._change_account(carla, role=Role.ADMIN)

        assert _heard(carla) == self.AS_ADMIN

    def test_someone_subscribed_after_it_was_asked_takes_it_from_nobody(self, admins, carla, service_account):
        admin, dora = admins
        session = _rt_session(service_account, audience=[(admin, True), (dora, True)])
        grant_access(carla, session.repo_id, "write")

        subscribe(service_account, session.repo_id, carla, admin)

        assert _heard(carla) == []
        assert _heard(admin) == _heard(dora) == self.AS_ADMIN

    def test_an_admin_who_holds_it_hears_it_as_a_subscriber(self, admins, service_account):
        admin, dora = admins
        self._ask(service_account, admin)

        assert _heard(admin) == self.AS_HOLDER
        assert _heard(dora) == []

    def test_an_admin_who_was_its_last_holder_keeps_it_as_an_admin(self, admins, service_account):
        admin, dora = admins
        self._ask(service_account, admin)

        ServiceAccountRepository.objects.get().unsubscribe(admin.pk)

        assert _heard(admin) == _heard(dora) == self.AS_ADMIN

    @pytest.mark.parametrize("status", [RunStatus.FAILED, RunStatus.SUCCESSFUL], ids=["failure", "finding"])
    def test_a_failure_or_finding_stays_with_the_people_it_was_stored_for(self, admins, carla, service_account, status):
        session = self._ask(service_account, carla, status=status)
        if status == RunStatus.SUCCESSFUL:
            RunEnvelope.objects.create(run=session.runs.get(), status=EnvelopeStatus.FOUND_ISSUES)

        ServiceAccountRepository.objects.remove(service_account, session.repo_id)

        assert NeedsYou(carla).count() == 1
        assert NeedsYou(admins[0]).count() == NeedsYou(admins[1]).count() == 0


@pytest.mark.django_db
class TestServiceAccountPauses:
    def test_its_paused_session_reaches_its_audience_as_admins(self, admins, member_user, service_account):
        admin, dora = admins
        session = _rt_session(service_account, status=RunStatus.SUCCESSFUL, audience=[(admin, True)], days_ago=1)
        _pause(session)

        assert _heard(admin) == [("paused", "RT", True)]
        assert _heard(dora) == []
        assert NeedsYou(member_user).count() == 0

    def test_a_member_its_audience_run_stores_hears_it_while_they_can_view_the_session(
        self, admins, member_user, service_account
    ):
        session = _rt_session(service_account, status=RunStatus.SUCCESSFUL, audience=[(member_user, True)], days_ago=1)
        _pause(session)

        assert NeedsYou(member_user).count() == 0
        grant_read_access(member_user, session.repo_id)
        assert _heard(member_user) == [("paused", "RT", True)]

    def test_a_paused_session_with_no_ended_run_reaches_every_active_admin(self, admins, service_account):
        session = _rt_session(service_account, status=RunStatus.RUNNING, days_ago=1)
        _pause(session)

        assert _heard(admins[0]) == _heard(admins[1]) == [("paused", "RT", True)]
        assert NeedsYou(admins[1]).count() == 1


@pytest.mark.django_db
class TestServiceAccountSchedules:
    def _failing(self, owner) -> ScheduledJob:
        job = ScheduledJob.objects.create(
            user=owner, name="nightly", prompt="p", repos=[{"repo_id": "acme/infra", "ref": ""}], frequency="daily"
        )
        fields = job.record_dispatch_failure(
            DispatchError.REPO_ACCESS_DENIED, at=timezone.now(), repo_ids=["acme/infra"]
        )
        job.save(update_fields=fields)
        return job

    def test_every_active_admin_hears_it_cant_run(self, admins, member_user, service_account):
        self._failing(service_account)

        assert _heard(admins[0]) == _heard(admins[1]) == [("cant-run", "RT", True)]
        assert NeedsYou(admins[1]).count() == 1
        assert NeedsYou(member_user).count() == 0
        assert NeedsYou(service_account).count() == 0

    def test_an_inactive_accounts_failing_schedule_lists_nothing_until_it_is_active_again(
        self, admins, service_account
    ):
        self._failing(service_account)
        User.objects.filter(pk=service_account.pk).update(is_active=False)
        assert _heard(admins[0]) == []
        assert NeedsYou(admins[0]).count() == 0

        User.objects.filter(pk=service_account.pk).update(is_active=True)

        assert _heard(admins[0]) == [("cant-run", "RT", True)]

    def test_a_persons_failing_schedule_reaches_its_owner_only(self, admins, member_user):
        self._failing(member_user)

        assert _heard(member_user) == [("cant-run", None, False)]
        assert NeedsYou(admins[0]).count() == 0


@pytest.mark.django_db
class TestServiceAccountCantRun:
    @staticmethod
    def _failing(account, *, is_active=True):
        User.objects.filter(pk=account.pk).update(
            default_agent_model="off:model-x", default_model_failing_since=timezone.now(), is_active=is_active
        )

    def test_every_active_admin_hears_it_once_with_its_model_and_start(self, admins, member_user, service_account):
        self._failing(service_account)

        [item] = NeedsYou(admins[1]).items()

        assert _heard(admins[0]) == _heard(admins[1]) == [("cant-run", "RT", False)]
        since = User.objects.get(pk=service_account.pk).default_model_failing_since
        assert (item.title, item.detail, item.url, item.at, item.time) == (
            "RT",
            "Default model off:model-x is no longer available",
            reverse("service_account_detail", args=[service_account.pk]),
            since,
            f"since {date_format(timezone.localtime(since), 'M j, H:i')}",
        )
        assert NeedsYou(admins[0]).count() == 1
        assert NeedsYou(member_user).count() == 0

    def test_an_inactive_account_or_a_closed_streak_lists_nothing(self, admins, service_account):
        self._failing(service_account, is_active=False)
        assert NeedsYou(admins[0]).count() == 0

        User.objects.filter(pk=service_account.pk).update(is_active=True, default_model_failing_since=None)
        assert _heard(admins[0]) == []


def _key(user, name="RT production", *, expires_at, revoked=False) -> APIKey:
    _, prefix, hashed = APIKey.objects.key_generator.generate()
    return APIKey.objects.create(
        user=user, name=name, prefix=prefix, hashed_key=hashed, expires_at=expires_at, revoked=revoked
    )


def _date(at: datetime) -> str:
    return timezone.localtime(at).strftime("%b %-d, %Y")


@pytest.mark.django_db
class TestServiceAccountKeys:
    def test_every_active_admin_lists_a_key_in_its_last_14_days_once(self, admins, member_user, service_account):
        expires_at = timezone.now() + timedelta(days=14)
        _key(service_account, expires_at=expires_at)

        [item] = NeedsYou(admins[1]).items()

        assert _heard(admins[0]) == _heard(admins[1]) == [("key-expiring", "RT", False)]
        assert (item.outcome, item.title, item.detail, item.url, item.time) == (
            KEY_EXPIRING,
            "RT",
            f'API key "RT production" expires {_date(expires_at)}',
            reverse("service_account_detail", args=[service_account.pk]) + "#api-keys",
            "in 14 days",
        )
        assert NeedsYou(admins[0]).count() == 1
        assert NeedsYou(member_user).count() == 0
        assert NeedsYou(User.objects.get(username="eli")).count() == 0

    @pytest.mark.parametrize("left", [timedelta(days=14), timedelta(days=9, hours=1), timedelta(minutes=5)])
    def test_its_days_are_the_ones_the_key_row_shows(self, admins, service_account, left):
        reading = NeedsYou(admins[0])
        _key(service_account, expires_at=reading.now + left)

        [item] = reading.items()
        [row] = ServiceAccountPage(service_account, viewer=admins[0], now=reading.now).key_rows()

        assert row.state == "expiring"
        assert item.time == (f"in {row.days_left} days" if row.days_left > 1 else "in 1 day")

    def test_an_expired_key_lists_one_expired_item_in_place_of_the_expiring_one(self, admins, service_account):
        expires_at = timezone.now() - timedelta(days=2)
        _key(service_account, expires_at=expires_at)

        [item] = NeedsYou(admins[0]).items()

        assert (item.outcome, item.title, item.detail, item.time, item.at) == (
            KEY_EXPIRED,
            "RT",
            f'API key "RT production" expired {_date(expires_at)}',
            f"since {_date(expires_at)}",
            expires_at,
        )
        assert item.url == reverse("service_account_detail", args=[service_account.pk]) + "#api-keys"
        assert NeedsYou(admins[0]).count() == 1

    def test_two_keys_in_their_last_days_list_one_item_each(self, admins, service_account):
        _key(service_account, expires_at=timezone.now() + timedelta(days=3))
        _key(service_account, "RT staging", expires_at=timezone.now() - timedelta(days=1))

        assert sorted(item.detail.split('"')[1] for item in NeedsYou(admins[0]).items()) == [
            "RT production",
            "RT staging",
        ]
        assert NeedsYou(admins[0]).count() == 2

    def test_no_item_for_a_key_that_never_expires_is_revoked_is_a_persons_or_is_15_days_out(
        self, admins, member_user, service_account
    ):
        _key(service_account, "never", expires_at=None)
        _key(service_account, "revoked", expires_at=timezone.now() + timedelta(days=1), revoked=True)
        _key(member_user, "member's", expires_at=timezone.now() + timedelta(days=1))
        _key(service_account, "later", expires_at=timezone.now() + timedelta(days=15))

        assert _heard(admins[0]) == []
        assert NeedsYou(admins[0]).count() == 0

    def test_an_inactive_accounts_keys_list_nothing_until_it_is_active_again(self, admins, service_account):
        _key(service_account, expires_at=timezone.now() + timedelta(days=3))
        User.objects.filter(pk=service_account.pk).update(is_active=False)
        assert NeedsYou(admins[0]).count() == 0
        assert _heard(admins[0]) == []

        User.objects.filter(pk=service_account.pk).update(is_active=True)

        assert _heard(admins[0]) == [("key-expiring", "RT", False)]

    def test_an_expired_key_ranks_with_failures_and_an_expiring_one_with_findings(self):
        def severity(outcome):
            return NeedsYouItem(outcome=outcome, title="", detail="", url="", at=None).severity

        assert severity(KEY_EXPIRED) == severity(ENVELOPE_OUTCOMES[EnvelopeStatus.FAILED])
        assert severity(KEY_EXPIRING) == severity(ENVELOPE_OUTCOMES[EnvelopeStatus.FOUND_ISSUES])
