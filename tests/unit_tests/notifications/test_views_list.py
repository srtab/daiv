import uuid
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

import pytest
from bs4 import BeautifulSoup
from notifications.choices import DeliveryStatus, EventType
from notifications.models import Notification, NotificationDelivery
from notifications.needs_you import NeedsYou
from sessions.models import Run, RunStatus, Session, SessionOrigin

from tests.unit_tests.conftest import choose_language
from tests.unit_tests.translation_stub import catalog

UPDATES = "/dashboard/notifications/?tab=updates"


def _failed_job(user, title="Fix the flaky test") -> Session:
    session = Session.objects.create(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="daiv/test", user=user, title=title
    )
    Run.objects.create(
        session=session, status=RunStatus.FAILED, trigger_type=SessionOrigin.UI_JOB, repo_id="daiv/test", user=user
    )
    return session


def _notification(user, subject, *, read=False) -> Notification:
    return Notification.objects.create(
        recipient=user,
        event_type="e",
        subject=subject,
        body="b",
        link_url="/",
        read_at=timezone.now() if read else None,
    )


@pytest.mark.django_db
class TestNotificationListView:
    def test_requires_login(self, client):
        response = client.get("/dashboard/notifications/")
        assert response.status_code in (302, 401)

    def test_lists_own_notifications(self, member_client, notification):
        response = member_client.get(UPDATES)
        assert response.status_code == 200
        assert "Hi" in response.content.decode()

    def test_does_not_list_others_notifications(self, member_client, admin_user):
        Notification.objects.create(
            recipient=admin_user, event_type="schedule.finished", subject="Secret", body="b", link_url="/"
        )
        response = member_client.get(UPDATES)
        assert "Secret" not in response.content.decode()

    def test_the_unread_filter_belongs_to_updates_only(self, member_client):
        filter_link = '[data-testid="updates-filter"] a[href="?tab=updates&unread=1"]'

        updates = BeautifulSoup(member_client.get(UPDATES).content, "html.parser")
        needs_you = BeautifulSoup(member_client.get("/dashboard/notifications/").content, "html.parser")

        assert updates.select_one(filter_link)
        assert not needs_you.select_one('[data-testid="updates-filter"]')

    def test_the_header_links_to_the_notification_channels(self, member_client):
        soup = BeautifulSoup(member_client.get(UPDATES).content, "html.parser")

        link = soup.select_one(".page-header").find("a", href=reverse("user_channels"))
        assert link.get_text(strip=True) == "Notification channels"

    def test_an_unread_row_has_a_labelled_muted_dot(self, member_client, member_user):
        _notification(member_user, "one")

        soup = BeautifulSoup(member_client.get(UPDATES).content, "html.parser")

        dot = soup.select_one('[data-notification-row] [aria-label="Unread"]')
        assert "bg-text-muted" in dot["class"]

    def test_rows_show_their_outcome(self, member_client, member_user):
        Notification.objects.create(
            recipient=member_user, event_type=EventType.PIPELINE_WATCH_EXHAUSTED, subject="s", body="b", link_url="/"
        )
        Notification.objects.create(
            recipient=member_user,
            event_type=EventType.JOB_BATCH_FINISHED,
            subject="s",
            body="b",
            link_url="/",
            context={"needs_input_count": 1},
        )
        content = member_client.get(UPDATES).content.decode()
        assert 'data-outcome="ci-still-failing"' in content
        assert 'data-outcome="needs-input"' in content
        assert "outcome--fail" in content

    def test_rows_hide_sent_deliveries_and_flag_failed_ones(self, member_client, member_user):
        sent = Notification.objects.create(
            recipient=member_user, event_type=EventType.JOB_FINISHED, subject="s", body="b", link_url="/"
        )
        NotificationDelivery.objects.create(
            notification=sent,
            channel_type="email",
            address="m@x.io",
            status=DeliveryStatus.SENT,
            delivered_at=timezone.now(),
        )
        content = member_client.get(UPDATES).content.decode()
        assert "Sent" not in content
        assert "not delivered" not in content

        NotificationDelivery.objects.create(
            notification=sent, channel_type="telegram", address="1", status=DeliveryStatus.FAILED
        )
        content = member_client.get(UPDATES).content.decode()
        assert "Telegram not delivered" in content

    def test_defaults_to_needs_you(self, member_client, member_user):
        _failed_job(member_user)
        _notification(member_user, "AN-UPDATE")

        content = member_client.get("/dashboard/notifications/").content.decode()

        assert 'data-testid="needs-you-items"' in content
        assert "Fix the flaky test" in content
        assert "AN-UPDATE" not in content

    def test_needs_you_empty_state_points_to_unread_updates(self, member_client, member_user):
        _notification(member_user, "one")
        _notification(member_user, "two")

        soup = BeautifulSoup(member_client.get("/dashboard/notifications/").content, "html.parser")

        assert "Nothing needs you right now" in soup.get_text()
        assert soup.select_one('a[href="?tab=updates&unread=1"]')["class"] == ["link"]

    def test_needs_you_empty_state_links_to_unread_updates_only_while_there_are_some(self, member_client):
        soup = BeautifulSoup(member_client.get("/dashboard/notifications/").content, "html.parser")

        assert "Nothing needs you right now" in soup.get_text()
        assert soup.select_one('a[href="?tab=updates&unread=1"]').parent["x-show"] == "$store.nav.unread > 0"

    def test_updates_pages_with_the_shared_pagination(self, member_client, member_user):
        for n in range(21):
            _notification(member_user, f"n{n}")
        choose_language(member_user, "pt")

        with catalog({"Next": "Seguinte", "Page %(number)s of %(total)s": "Página %(number)s de %(total)s"}, code="pt"):
            soup = BeautifulSoup(member_client.get(UPDATES).content, "html.parser")

        assert "Página 1 de 2" in soup.get_text()
        assert "Seguinte" in soup.select_one('a[href="?tab=updates&page=2"]').get_text()

    def test_updates_lists_the_history(self, member_client, member_user, admin_user):
        _notification(member_user, "OLDER-NOTIF", read=True)
        _notification(member_user, "NEWER-NOTIF")
        _notification(admin_user, "THEIR-NOTIF")

        content = member_client.get(UPDATES).content.decode()

        assert content.index("NEWER-NOTIF") < content.index("OLDER-NOTIF")
        assert "THEIR-NOTIF" not in content
        assert "needs-you-items" not in content

    def test_updates_unread_only(self, member_client, member_user):
        _notification(member_user, "PENDING-NOTIF")
        _notification(member_user, "SEEN-NOTIF", read=True)

        content = member_client.get(f"{UPDATES}&unread=1").content.decode()

        assert "PENDING-NOTIF" in content
        assert "SEEN-NOTIF" not in content

    @pytest.mark.parametrize(("status", "unread_only"), [("unread", True), ("read", False), ("all", False)])
    def test_legacy_status_links(self, member_client, member_user, status, unread_only):
        _notification(member_user, "PENDING-NOTIF")
        _notification(member_user, "SEEN-NOTIF", read=True)

        response = member_client.get(f"/dashboard/notifications/?status={status}")

        content = response.content.decode()
        assert (response.context["tab"], response.context["unread_only"]) == ("updates", unread_only)
        assert "PENDING-NOTIF" in content
        assert ("SEEN-NOTIF" in content) is not unread_only

    def test_tabs_show_the_needs_you_count(self, member_client, member_user):
        _failed_job(member_user)

        soup = BeautifulSoup(member_client.get("/dashboard/notifications/").content, "html.parser")

        tabs = soup.select_one('nav[data-testid="notification-tabs"]')
        needs_you, updates = tabs.select("a")
        assert needs_you["aria-current"] == "page"
        assert needs_you.select_one(".segmented-nav__count").get_text() == "1"
        assert not updates.has_attr("aria-current")

    def test_the_needs_you_tab_counts_the_items_it_lists(self, member_client, member_user):
        _failed_job(member_user)

        with patch.object(NeedsYou, "count") as recount:
            content = member_client.get("/dashboard/notifications/").content.decode()

        recount.assert_not_called()
        assert "needs_you_count: 1" in content

    def test_mark_all_as_read_and_the_unread_dot_follow_the_live_unread_count(self, member_client, member_user):
        soup = BeautifulSoup(member_client.get(UPDATES).content, "html.parser")

        mark_all = soup.select_one('form[action="/dashboard/notifications/read-all/"]')
        dot = soup.select_one('nav[data-testid="notification-tabs"] [aria-label="Unread updates"]')
        assert mark_all["x-show"] == dot["x-show"] == "$store.nav.unread > 0"


@pytest.mark.django_db
class TestMarkAsRead:
    def test_marks_single_as_read(self, member_client, notification):
        response = member_client.post(f"/dashboard/notifications/{notification.id}/read/")
        assert response.status_code == 204
        notification.refresh_from_db()
        assert notification.read_at is not None

    def test_idempotent_mark_as_read(self, member_client, notification):
        notification.mark_as_read()
        original_read_at = notification.read_at
        member_client.post(f"/dashboard/notifications/{notification.id}/read/")
        notification.refresh_from_db()
        assert notification.read_at == original_read_at

    def test_404_on_other_user_notification(self, member_client, admin_user):
        other = Notification.objects.create(
            recipient=admin_user, event_type="schedule.finished", subject="x", body="b", link_url="/"
        )
        response = member_client.post(f"/dashboard/notifications/{other.id}/read/")
        assert response.status_code == 404

    def test_mark_all_as_read_redirects(self, member_client, member_user):
        for i in range(3):
            Notification.objects.create(
                recipient=member_user,
                event_type="schedule.finished",
                source_type="sessions.Run",
                source_id=f"run-{i}",
                subject=f"s{i}",
                body="b",
                link_url="/",
            )
        response = member_client.post("/dashboard/notifications/read-all/")
        assert response.status_code == 302
        assert response["Location"] == reverse("notifications:list") + "?tab=updates"
        assert Notification.objects.filter(recipient=member_user, read_at__isnull=True).count() == 0


@pytest.mark.django_db
class TestMarkAsUnread:
    def test_marks_own_read_notification_unread(self, member_client, notification):
        notification.mark_as_read()

        response = member_client.post(reverse("notifications:mark_unread", args=[notification.id]))

        assert response.status_code == 200
        assert 'aria-label="Unread"' in response.content.decode()
        notification.refresh_from_db()
        assert notification.read_at is None

    def test_404_on_other_user_notification(self, member_client, admin_user):
        theirs = _notification(admin_user, "x", read=True)

        response = member_client.post(reverse("notifications:mark_unread", args=[theirs.id]))

        assert response.status_code == 404
        theirs.refresh_from_db()
        assert theirs.read_at is not None

    def test_get_is_not_allowed(self, member_client, notification):
        response = member_client.get(reverse("notifications:mark_unread", args=[notification.id]))

        assert response.status_code == 405


@pytest.mark.django_db
class TestNotificationRow:
    def _row(self, client, notification):
        soup = BeautifulSoup(client.get(UPDATES).content, "html.parser")
        return soup.select_one(f'[data-notification-row="{notification.id}"]')

    def test_a_read_row_offers_mark_unread_beside_its_link(self, member_client, notification):
        notification.mark_as_read()

        row = self._row(member_client, notification)

        button = row.select_one("button")
        assert button["hx-post"] == reverse("notifications:mark_unread", args=[notification.id])
        assert "Mark unread" in button.get_text()
        assert {"btn-secondary", "btn-sm"} <= set(button["class"])
        assert button.find_parent("a") is None
        assert row.select_one("a")["href"] == notification.link_url

    def test_an_unread_row_has_no_mark_unread(self, member_client, notification):
        row = self._row(member_client, notification)

        assert row.select_one("button") is None

    def test_a_row_heard_as_an_admin_says_so(self, admin_client, admin_user):
        heard_as_admin, own = (
            Notification.objects.create(
                recipient=admin_user,
                event_type=EventType.JOB_FINISHED,
                source_id=source_id,
                subject="s",
                body="b",
                link_url="/",
                context=context,
            )
            for source_id, context in (("1", {"as_admin": True}), ("2", {}))
        )

        assert self._row(admin_client, heard_as_admin).select_one(".meta-pill").get_text(strip=True) == "As admin"
        assert self._row(admin_client, own).select_one(".meta-pill") is None
