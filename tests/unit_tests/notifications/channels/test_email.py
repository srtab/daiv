import time
from unittest.mock import patch

from django.core import mail
from django.utils import timezone

import pytest
from bs4 import BeautifulSoup
from notifications.channels.email import EmailChannel
from notifications.models import Notification, NotificationDelivery, UserChannelBinding

from codebase.base import GitPlatform
from codebase.conf import settings as codebase_settings


@pytest.mark.django_db
class TestEmailChannelResolveAddress:
    def test_returns_binding_address(self, member_user):
        UserChannelBinding.objects.create(
            user=member_user, channel_type="email", address="alt@test.com", is_verified=True, verified_at=timezone.now()
        )
        assert EmailChannel().resolve_address(member_user) == "alt@test.com"

    def test_returns_none_when_no_binding(self, member_user):
        UserChannelBinding.objects.filter(user=member_user, channel_type="email").delete()
        assert EmailChannel().resolve_address(member_user) is None

    def test_skips_unverified_bindings(self, member_user):
        UserChannelBinding.objects.filter(user=member_user, channel_type="email").delete()
        UserChannelBinding.objects.create(
            user=member_user, channel_type="email", address="unverified@test.com", is_verified=False
        )
        assert EmailChannel().resolve_address(member_user) is None

    def test_prefers_most_recently_updated_verified_binding(self, member_user):
        UserChannelBinding.objects.filter(user=member_user, channel_type="email").delete()
        UserChannelBinding.objects.create(
            user=member_user, channel_type="email", address="old@test.com", is_verified=True, verified_at=timezone.now()
        )
        # Sleep briefly to guarantee a distinct timestamp for modified
        time.sleep(0.05)
        UserChannelBinding.objects.create(
            user=member_user, channel_type="email", address="new@test.com", is_verified=True, verified_at=timezone.now()
        )
        assert EmailChannel().resolve_address(member_user) == "new@test.com"


@pytest.mark.django_db
class TestEmailChannelSend:
    def test_sends_email_via_django_outbox(self, member_user):
        n = Notification.objects.create(
            recipient=member_user,
            event_type="schedule.finished",
            subject="Job finished",
            body="Your job has finished.",
            link_url="http://test/dashboard/activity/abc/",
        )
        d = NotificationDelivery.objects.create(notification=n, channel_type="email", address="a@test.com")
        EmailChannel().send(n, d)

        assert len(mail.outbox) == 1
        message = mail.outbox[0]
        assert message.subject.endswith("Job finished")
        assert message.subject.startswith("[")
        assert message.to == ["a@test.com"]
        assert "Your job has finished." in message.body

    def test_subject_is_prefixed_with_site_name(self, member_user):
        from django.contrib.sites.models import Site

        Site.objects.filter(pk=1).update(name="DAIV")
        n = Notification.objects.create(
            recipient=member_user, event_type="schedule.finished", subject="Run succeeded", body="b", link_url="/"
        )
        d = NotificationDelivery.objects.create(notification=n, channel_type="email", address="a@test.com")
        EmailChannel().send(n, d)

        assert mail.outbox[0].subject == "[DAIV] Run succeeded"


@pytest.mark.django_db
class TestEmailMergeRequestButton:
    SESSION = "https://example.com/dashboard/sessions/abc/"
    MERGE_REQUEST = "https://git.example/acme/web/-/merge_requests/7"

    def _send(self, user, *, platform=GitPlatform.GITLAB, **context):
        notification = Notification.objects.create(
            recipient=user,
            event_type="job.finished",
            subject="s",
            body="b",
            link_url="/dashboard/sessions/abc/",
            context=context,
        )
        delivery = NotificationDelivery.objects.create(
            notification=notification, channel_type="email", address="a@test.com"
        )
        with patch.object(codebase_settings, "CLIENT", platform):
            EmailChannel().send(notification, delivery)
        message = mail.outbox[-1]
        soup = BeautifulSoup(message.alternatives[0][0], "html.parser")
        return message.body, soup, [(" ".join(a.text.split()), a["href"]) for a in soup.find_all("a")]

    @pytest.mark.parametrize(
        ("platform", "label"),
        [(GitPlatform.GITLAB, "Review merge request"), (GitPlatform.GITHUB, "Review pull request")],
    )
    def test_the_button_opens_the_merge_request_and_a_text_link_the_result(self, member_user, platform, label):
        text, soup, links = self._send(member_user, platform=platform, review_url=self.MERGE_REQUEST)

        assert links[:2] == [(label, self.MERGE_REQUEST), ("View full result", self.SESSION)]
        assert "display: inline-block" in soup.find("a", href=self.MERGE_REQUEST)["style"]
        assert "display: inline-block" not in soup.find("a", href=self.SESSION)["style"]
        assert f"{label}: {self.MERGE_REQUEST}\nView full result: {self.SESSION}\n" in text

    def test_without_one_the_button_opens_the_result(self, member_user):
        text, soup, links = self._send(member_user, merge_request_urls=[self.MERGE_REQUEST])

        assert ("View full result", self.SESSION) in links
        assert "display: inline-block" in soup.find("a", href=self.SESSION)["style"]
        assert "Review merge request" not in text + soup.text

    @pytest.mark.parametrize(
        ("platform", "label"), [(GitPlatform.GITLAB, "Merge request"), (GitPlatform.GITHUB, "Pull request")]
    )
    def test_the_details_use_the_platforms_word(self, member_user, platform, label):
        text, soup, _links = self._send(member_user, platform=platform, merge_request_urls=[self.MERGE_REQUEST])

        assert f"{label}:\n" in text
        assert label in soup.text
