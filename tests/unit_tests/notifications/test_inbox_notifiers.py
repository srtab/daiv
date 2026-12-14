from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

import pytest
from notifications.choices import EventType
from notifications.models import Notification, RunAudience
from notifications.policy import SOURCE_SESSION
from sessions.inbox.policy import WakePolicy
from sessions.models import EventKind, QuietReason, Run, RunStatus, Session, SessionOrigin

from accounts.models import Role, User
from tests.unit_tests.sessions.conftest import grant_read_access
from tests.unit_tests.sessions.inbox.conftest import make_event

pytestmark = pytest.mark.django_db(transaction=True)


def _session(user) -> Session:
    return Session.objects.create(
        thread_id="t-paused", origin=SessionOrigin.CHAT, repo_id="group/repo", title="Fix CI", user=user
    )


def _block(session: Session, *, minutes_ago: int):
    return make_event(
        session,
        EventKind.CI_FAILED,
        wake=False,
        reason=QuietReason.RUN_LIMIT,
        created_at=timezone.now() - timedelta(minutes=minutes_ago),
    )


def test_the_owner_is_told_once_per_streak(member_user):
    session = _session(member_user)
    first = _block(session, minutes_ago=10)

    WakePolicy(session).report_run_limit()
    _block(session, minutes_ago=5)
    WakePolicy(session).report_run_limit()

    notification = Notification.objects.get()
    assert notification.recipient == member_user
    assert (notification.source_type, notification.source_id) == (SOURCE_SESSION, f"t-paused:{first.pk}")
    assert notification.event_type == EventType.INBOX_PAUSED
    assert notification.link_url == reverse("session_detail", kwargs={"thread_id": "t-paused"})
    assert notification.context["runs_in_a_row"] == 3
    assert "3 times in a row" in notification.body


def test_a_person_starting_a_run_begins_a_new_streak(member_user):
    session = _session(member_user)
    _block(session, minutes_ago=30)
    WakePolicy(session).report_run_limit()
    Run.objects.create(
        session=session,
        trigger_type=SessionOrigin.CHAT,
        repo_id="group/repo",
        status=RunStatus.SUCCESSFUL,
        created_at=timezone.now() - timedelta(minutes=20),
    )
    _block(session, minutes_ago=5)

    WakePolicy(session).report_run_limit()

    assert Notification.objects.count() == 2


def test_a_session_without_an_owner_tells_no_one():
    session = _session(None)
    _block(session, minutes_ago=1)

    WakePolicy(session).report_run_limit()

    assert Notification.objects.count() == 0


def test_the_sessions_merge_requests_the_owner_can_read_travel_with_the_notice(member_user):
    grant_read_access(member_user, "group/repo")
    session = _session(member_user)
    Run.objects.create(
        session=session,
        trigger_type=SessionOrigin.PIPELINE_WEBHOOK,
        repo_id="group/repo",
        status=RunStatus.SUCCESSFUL,
        merge_requests=[
            {"repo_id": "group/repo", "merge_request_id": 3, "web_url": "https://git/group/repo/-/merge_requests/3"},
            {"repo_id": "group/mod", "merge_request_id": 1, "web_url": "https://git/group/mod/-/merge_requests/1"},
        ],
    )
    _block(session, minutes_ago=1)

    WakePolicy(session).report_run_limit()

    context = Notification.objects.get().context
    assert context["merge_request_urls"] == ["https://git/group/repo/-/merge_requests/3"]
    assert context["merge_request_urls_overflow"] == 0


PAUSED = (
    "DAIV ran 3 times in a row on this session without anyone asking, so it stopped acting on CI failures and "
    "delegated jobs there. They're still remembered. Send a message or mention DAIV to pick it up again."
)


@pytest.fixture
def admins(admin_user):
    """The active admins, admin and dora; eli is an inactive admin."""
    dora = User.objects.create_user(username="dora", email="dora@test.com", role=Role.ADMIN)
    User.objects.create_user(username="eli", email="eli@test.com", role=Role.ADMIN, is_active=False)
    return [admin_user, dora]


def test_a_service_accounts_session_tells_every_active_admin_why(service_account, admins, member_user):
    why = "RT's runs on group/repo reach every admin, so you got this as an admin."
    session = _session(service_account)
    _block(session, minutes_ago=1)

    WakePolicy(session).report_run_limit()

    notifications = list(Notification.objects.select_related("recipient"))
    assert {notification.recipient.username for notification in notifications} == {"admin", "dora"}
    for notification in notifications:
        assert notification.subject == "DAIV paused RT's session on group/repo"
        assert notification.body == f"{PAUSED}\n\n{why}"
        assert notification.context["why"] == why


def test_people_chosen_for_a_service_accounts_last_ended_run_are_told_without_a_why(
    service_account, admins, member_user
):
    session = _session(service_account)
    run = Run.objects.create(
        session=session,
        trigger_type=SessionOrigin.API_JOB,
        repo_id="group/repo",
        status=RunStatus.SUCCESSFUL,
        user=service_account,
        created_at=timezone.now() - timedelta(minutes=20),
    )
    RunAudience.objects.create(run=run, user=member_user, fallback=False)
    _block(session, minutes_ago=5)

    WakePolicy(session).report_run_limit()

    notification = Notification.objects.get()
    assert notification.recipient == member_user
    assert notification.body == PAUSED
    assert "why" not in notification.context
