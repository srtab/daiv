from unittest.mock import patch

from django.core import mail

import pytest

from accounts.emails import send_welcome_email
from accounts.models import Role, User
from tests.unit_tests.conftest import choose_language
from tests.unit_tests.translation_stub import catalog, shipped


@pytest.fixture
def user(db):
    return User.objects.create_user(
        username="testuser",
        email="test@example.com",
        password="testpass123",  # noqa: S106
        role=Role.MEMBER,
    )


@pytest.mark.django_db
class TestSendWelcomeEmail:
    def test_sends_email_successfully(self, user):
        result = send_welcome_email(user, "https://example.com/login/")
        assert result is True
        assert len(mail.outbox) == 1
        assert mail.outbox[0].to == ["test@example.com"]
        assert mail.outbox[0].subject.startswith("[")
        assert "You've been invited" in mail.outbox[0].subject

    def test_returns_false_on_send_failure(self, user):
        with patch("accounts.emails.send_mail", side_effect=OSError("SMTP connection refused")):
            result = send_welcome_email(user, "https://example.com/login/")
        assert result is False
        assert len(mail.outbox) == 0

    def test_returns_false_on_template_error(self, user):
        with patch("accounts.emails.render_to_string", side_effect=Exception("template error")):
            result = send_welcome_email(user, "https://example.com/login/")
        assert result is False


@pytest.mark.django_db
class TestWelcomeLanguage:
    PT = shipped("core", "accounts")

    def test_a_new_person_who_chose_portuguese_is_welcomed_in_portuguese(self, user):
        choose_language(user, "pt")

        with catalog(self.PT, code="pt"):
            send_welcome_email(user, "https://example.com/login/")

        message = mail.outbox[0]
        assert self.PT["You've been invited"] in message.subject
        assert '<html lang="pt">' in message.alternatives[0][0]

    def test_a_new_person_without_a_language_is_welcomed_in_the_instance_default(self, user, portuguese_default):
        with catalog(self.PT, code="pt"):
            send_welcome_email(user, "https://example.com/login/")

        assert self.PT["You've been invited"] in mail.outbox[0].subject

    def test_with_nothing_chosen_the_welcome_is_english(self, user):
        send_welcome_email(user, "https://example.com/login/")

        assert '<html lang="en">' in mail.outbox[0].alternatives[0][0]
