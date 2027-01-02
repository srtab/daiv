from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

import pytest
from allauth.socialaccount.models import SocialAccount
from notifications.choices import EventType
from notifications.models import Notification, RunAudience
from notifications.policy import SOURCE_SESSION
from sessions.inbox.policy import WakePolicy
from sessions.models import EventKind, QuietReason, Run, RunStatus, Session, SessionOrigin

from accounts.models import User
from codebase.models import RepositoryAccess
from tests.unit_tests.conftest import choose_language
from tests.unit_tests.notifications.conftest import LONGEST_REPO
from tests.unit_tests.sessions.conftest import grant_read_access
from tests.unit_tests.sessions.inbox.conftest import make_event
from tests.unit_tests.translation_stub import catalog, shipped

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
    assert "review_url" not in context


PAUSED = (
    "DAIV ran 3 times in a row on this session without anyone asking, so it stopped acting on CI failures and "
    "delegated jobs there. They're still remembered. Send a message or mention DAIV to pick it up again."
)


def test_a_service_accounts_session_tells_every_active_admin_why(service_account, admins, member_user):
    why = "No subscriber of group/repo can read it, so every admin got this. Add a subscriber on RT's page."
    session = _session(service_account)
    _block(session, minutes_ago=1)

    WakePolicy(session).report_run_limit()

    notifications = list(Notification.objects.select_related("recipient"))
    assert {notification.recipient.username for notification in notifications} == {"admin", "dora"}
    for notification in notifications:
        assert notification.subject == "DAIV paused RT's session on group/repo"
        assert notification.body == f"{PAUSED}\n\n{why}"
        assert notification.context["why"] == why


def test_a_service_accounts_paused_session_with_the_longest_names_is_still_told(longest_named, admins):
    session = _session(longest_named)
    Session.objects.filter(pk=session.pk).update(repo_id=LONGEST_REPO)
    session.refresh_from_db()
    _block(session, minutes_ago=1)

    WakePolicy(session).report_run_limit()

    subjects = Notification.objects.values_list("subject", flat=True)
    assert len(subjects) == 2
    for subject in subjects:
        assert len(subject) <= 255
        assert subject.startswith("DAIV paused aaa")
        assert "'s session on acme/rrr" in subject


def test_subscribers_of_a_service_accounts_last_ended_run_are_told_why_and_no_admin_is(
    service_account, admins, member_user
):
    carla = User.objects.create_user(username="carla", email="carla@test.com")
    SocialAccount.objects.create(user=carla, provider="gitlab", uid="uid-carla")
    RepositoryAccess.objects.create(
        provider="gitlab",
        uid="uid-carla",
        username="carla",
        repo_id="group/repo",
        access_level="write",
        synced_at=timezone.now(),
    )
    grant_read_access(member_user, "group/repo")
    session = _session(service_account)
    run = Run.objects.create(
        session=session,
        trigger_type=SessionOrigin.API_JOB,
        repo_id="group/repo",
        status=RunStatus.SUCCESSFUL,
        user=service_account,
        created_at=timezone.now() - timedelta(minutes=20),
    )
    RunAudience.objects.bulk_create([RunAudience(run=run, user=p, fallback=False) for p in (carla, member_user)])
    _block(session, minutes_ago=5)

    WakePolicy(session).report_run_limit()

    subscribed = "You get RT's runs on group/repo because an admin subscribed you."
    read_only = f"{subscribed} You can read this session; answering needs write access."
    told = {n.recipient.username: (n.body, n.context["why"]) for n in Notification.objects.select_related("recipient")}
    assert told == {
        "carla": (f"{PAUSED}\n\n{subscribed}", subscribed),
        "member": (f"{PAUSED}\n\n{read_only}", read_only),
    }


def test_a_portuguese_owner_is_told_in_portuguese(member_user):
    choose_language(member_user, "pt")
    session = _session(member_user)
    _block(session, minutes_ago=10)
    entries = shipped("notifications")

    with catalog(entries, code="pt"):
        WakePolicy(session).report_run_limit()

    notification = Notification.objects.get()
    assert notification.language == "pt"
    assert notification.subject == entries["DAIV paused on {name}"].format(name="Fix CI")
    assert notification.context["status_label"] == entries["Paused"]
