import logging
from unittest.mock import Mock, patch

from django.contrib.messages import get_messages
from django.core import mail
from django.test import RequestFactory
from django.urls import reverse

import pytest
from allauth.account.adapter import get_adapter
from allauth.account.models import EmailAddress
from allauth.core import context as allauth_context
from bs4 import BeautifulSoup
from pydantic import SecretStr

from accounts.adapter import AccountAdapter, SocialAccountAdapter
from accounts.models import Role, User
from codebase.base import GitPlatform
from tests.unit_tests.conftest import choose_language, sign_in_by_code
from tests.unit_tests.translation_stub import catalog, shipped


@pytest.fixture
def adapter():
    return SocialAccountAdapter()


@pytest.fixture
def user_in_db(db):
    return User.objects.create_user(
        username="existing",
        email="existing@test.com",
        password="testpass123",  # noqa: S106
        role=Role.MEMBER,
    )


def _make_sociallogin(email: str | None) -> Mock:
    sociallogin = Mock()
    sociallogin.user.email = email
    return sociallogin


@pytest.mark.django_db
class TestAccountAdapterSendNotificationMail:
    """Passkey added/removed notifications routed through AccountAdapter (accounts/adapter.py)."""

    def _notify(self, user, prefix):
        from django.test import RequestFactory

        from allauth.account.adapter import get_adapter
        from allauth.core import context as allauth_context

        # allauth reads the request from its thread-local context; the views
        # always run inside a real request, so emulate one here.
        request = RequestFactory().get("/")
        with allauth_context.request_context(request):
            get_adapter().send_notification_mail(prefix, user)

    def test_added_notification_uses_daiv_templates(self, user_in_db):
        self._notify(user_in_db, "mfa/email/webauthn_added")
        assert len(mail.outbox) == 1
        message = mail.outbox[0]
        assert "example.com" in message.subject
        assert "A new passkey was added" in message.subject
        assert message.to == [user_in_db.email]
        assert "Touch ID, Windows Hello" in message.body
        assert "Touch ID, Windows Hello" in message.alternatives[0][0]

    def test_removed_notification_uses_daiv_templates(self, user_in_db):
        self._notify(user_in_db, "mfa/email/webauthn_removed")
        assert len(mail.outbox) == 1
        message = mail.outbox[0]
        assert "A passkey was removed" in message.subject
        assert "IP address" in message.body

    @pytest.mark.parametrize("prefix", ["mfa/email/webauthn_added", "mfa/email/webauthn_removed"])
    def test_passkey_notifications_name_where_passkeys_are(self, user_in_db, prefix):
        self._notify(user_in_db, prefix)

        html = " ".join(BeautifulSoup(mail.outbox[0].alternatives[0][0], "html.parser").get_text().split())
        for text in (mail.outbox[0].body, html):
            assert "Passkeys in DAIV's settings" in text
            assert "account menu" not in text

    def test_non_passkey_prefix_falls_through_to_allauth(self, user_in_db):
        # Non-passkey prefixes (TOTP/recovery codes, not mounted in this repo) go to
        # allauth's default implementation: its own plain-text templates, not ours.
        self._notify(user_in_db, "mfa/email/totp_activated")
        assert len(mail.outbox) == 1
        message = mail.outbox[0]
        assert "Authenticator App Activated" in message.subject
        assert "Authenticator app activated" in message.body
        assert "Touch ID" not in message.body

    def test_socialaccount_notification_gets_daiv_html_alternative(self, user_in_db):
        self._notify(user_in_db, "socialaccount/email/account_connected")
        assert len(mail.outbox) == 1
        message = mail.outbox[0]
        assert "A third-party account was connected" in message.alternatives[0][0]

    def test_respects_email_notifications_kill_switch(self, user_in_db, settings):
        settings.ACCOUNT_EMAIL_NOTIFICATIONS = False
        self._notify(user_in_db, "mfa/email/webauthn_added")
        assert mail.outbox == []

    def test_send_failure_does_not_propagate(self, user_in_db):
        # The passkey operation must succeed even if SMTP is down.
        with patch("allauth.account.adapter.DefaultAccountAdapter.render_mail", side_effect=OSError("SMTP down")):
            self._notify(user_in_db, "mfa/email/webauthn_added")
        assert mail.outbox == []


class TestAccountAdapterLoginStages:
    def test_mfa_authenticate_stage_is_dropped(self):
        from allauth.account.adapter import get_adapter

        stages = get_adapter().get_login_stages()
        assert AccountAdapter.MFA_AUTHENTICATE_STAGE not in stages
        assert "allauth.account.stages.LoginByCodeStage" in stages


@pytest.mark.django_db
class TestSocialAccountAdapterSignup:
    def test_existing_email_does_not_authorize_new_account_creation(self, adapter, user_in_db):
        sociallogin = _make_sociallogin("existing@test.com")
        assert adapter.is_open_for_signup(Mock(), sociallogin) is False

    def test_existing_email_case_does_not_unlock_closed_signup(self, adapter, user_in_db):
        sociallogin = _make_sociallogin("EXISTING@TEST.COM")
        assert adapter.is_open_for_signup(Mock(), sociallogin) is False

    def test_denies_signup_when_email_not_in_db(self, adapter, user_in_db):
        sociallogin = _make_sociallogin("unknown@test.com")
        assert adapter.is_open_for_signup(Mock(), sociallogin) is False

    def test_denies_signup_when_email_is_empty(self, adapter, user_in_db):
        sociallogin = _make_sociallogin("")
        assert adapter.is_open_for_signup(Mock(), sociallogin) is False

    def test_denies_signup_when_email_is_none(self, adapter, user_in_db):
        sociallogin = _make_sociallogin(None)
        assert adapter.is_open_for_signup(Mock(), sociallogin) is False

    def test_allows_first_signup_on_fresh_install(self, adapter, db):
        assert not User.objects.exists()
        sociallogin = _make_sociallogin("first@test.com")
        assert adapter.is_open_for_signup(Mock(), sociallogin) is True

    def test_allows_unknown_email_when_signup_open(self, adapter, user_in_db):
        from accounts.adapter import site_settings

        sociallogin = _make_sociallogin("newcomer@test.com")
        with patch.object(site_settings, "auth_signup_open", True):
            assert adapter.is_open_for_signup(Mock(), sociallogin) is True

    def test_denies_empty_email_even_when_signup_open(self, adapter, user_in_db):
        from accounts.adapter import site_settings

        sociallogin = _make_sociallogin("")
        with patch.object(site_settings, "auth_signup_open", True):
            assert adapter.is_open_for_signup(Mock(), sociallogin) is False


@pytest.mark.django_db
class TestSocialAccountAdapterSaveUser:
    @pytest.fixture(autouse=True)
    def _allow_signup_for_role_assignment_tests(self):
        with patch("accounts.adapter.site_settings") as settings:
            settings.auth_signup_open = True
            yield

    def _create_user_via_save(self, adapter, email, username):
        """Helper that mocks super().save_user() to create a real user, then runs our save_user."""
        user = User(username=username, email=email)
        user.set_unusable_password()
        sociallogin = Mock()

        with patch.object(SocialAccountAdapter.__bases__[0], "save_user", return_value=user) as mock_super:
            mock_super.side_effect = lambda req, sl, form=None: User.objects.create(
                username=username,
                email=email,
                password="!",  # noqa: S106
            )
            return adapter.save_user(Mock(), sociallogin)

    def test_first_user_gets_admin_role(self, adapter, db):
        user = self._create_user_via_save(adapter, "first@test.com", "first")
        user.refresh_from_db()
        assert user.role == Role.ADMIN

    def test_second_user_keeps_member_role(self, adapter, db):
        # Create first user (gets admin)
        self._create_user_via_save(adapter, "first@test.com", "first")
        # Create second user (stays member)
        user2 = self._create_user_via_save(adapter, "second@test.com", "second")
        user2.refresh_from_db()
        assert user2.role == Role.MEMBER

    def test_promotes_when_no_admin_exists(self, adapter, db):
        # Create a member user directly (simulating a user created by admin but no admin exists)
        User.objects.create_user(username="member", email="member@test.com", password="!", role=Role.MEMBER)  # noqa: S106
        # Next user via social login should get admin since no admin exists
        user = self._create_user_via_save(adapter, "new@test.com", "new")
        user.refresh_from_db()
        assert user.role == Role.ADMIN


class TestSocialAccountAdapterListApps:
    @pytest.fixture(autouse=True)
    def _clear_site_config_cache(self, db):
        from django.core.cache import cache

        cache.clear()

    @pytest.fixture
    def login_mocks(self):
        with (
            patch("accounts.adapter.codebase_settings") as mock_codebase,
            patch("accounts.adapter.site_settings") as mock_site,
        ):
            mock_site.auth_login_enabled = True
            yield mock_site, mock_codebase

    def test_returns_empty_when_login_disabled(self, adapter):
        with patch("accounts.adapter.site_settings") as mock_site:
            mock_site.auth_login_enabled = False
            result = adapter.list_apps(Mock())
            assert result == []

    def test_returns_empty_when_client_id_is_none(self, adapter, login_mocks):
        mock_site, mock_codebase = login_mocks
        mock_codebase.CLIENT = GitPlatform.GITLAB
        mock_site.auth_client_id = None
        mock_site.auth_client_secret = SecretStr("some-secret")
        assert adapter.list_apps(Mock()) == []

    def test_returns_empty_when_secret_is_none(self, adapter, login_mocks):
        mock_site, mock_codebase = login_mocks
        mock_codebase.CLIENT = GitPlatform.GITLAB
        mock_site.auth_client_id = "some-id"
        mock_site.auth_client_secret = None
        assert adapter.list_apps(Mock()) == []

    def test_returns_empty_for_non_matching_provider(self, adapter, login_mocks):
        mock_site, mock_codebase = login_mocks
        mock_codebase.CLIENT = GitPlatform.GITLAB
        mock_site.auth_client_id = "some-id"
        mock_site.auth_client_secret = SecretStr("some-secret")
        assert adapter.list_apps(Mock(), provider="github") == []

    def test_returns_app_for_matching_gitlab(self, adapter, login_mocks):
        mock_site, mock_codebase = login_mocks
        mock_codebase.CLIENT = GitPlatform.GITLAB
        mock_site.auth_client_id = "gl-client-id"
        mock_site.auth_client_secret = SecretStr("gl-secret")
        mock_site.auth_gitlab_url = "https://gitlab.example.com"
        mock_site.auth_gitlab_server_url = "http://gitlab:8080"
        result = adapter.list_apps(Mock())
        assert len(result) == 1
        app = result[0]
        assert app.provider == "gitlab"
        assert app.client_id == "gl-client-id"
        assert app.secret == "gl-secret"  # noqa: S105
        assert app.settings["gitlab_url"] == "https://gitlab.example.com"
        assert app.settings["gitlab_server_url"] == "http://gitlab:8080"

    def test_returns_app_for_matching_github(self, adapter, login_mocks):
        mock_site, mock_codebase = login_mocks
        mock_codebase.CLIENT = GitPlatform.GITHUB
        mock_site.auth_client_id = "gh-client-id"
        mock_site.auth_client_secret = SecretStr("gh-secret")
        result = adapter.list_apps(Mock())
        assert len(result) == 1
        app = result[0]
        assert app.provider == "github"
        assert app.client_id == "gh-client-id"
        assert app.secret == "gh-secret"  # noqa: S105
        assert app.settings == {}

    def test_handles_plain_string_secret(self, adapter, login_mocks):
        mock_site, mock_codebase = login_mocks
        mock_codebase.CLIENT = GitPlatform.GITHUB
        mock_site.auth_client_id = "gh-client-id"
        mock_site.auth_client_secret = "plain-secret"  # noqa: S105
        result = adapter.list_apps(Mock())
        assert len(result) == 1
        assert result[0].secret == "plain-secret"  # noqa: S105

    def test_gitlab_defaults_url_when_not_set(self, adapter, login_mocks):
        mock_site, mock_codebase = login_mocks
        mock_codebase.CLIENT = GitPlatform.GITLAB
        mock_site.auth_client_id = "gl-client-id"
        mock_site.auth_client_secret = SecretStr("gl-secret")
        mock_site.auth_gitlab_url = "https://gitlab.com"
        mock_site.auth_gitlab_server_url = None
        result = adapter.list_apps(Mock())
        assert result[0].settings["gitlab_url"] == "https://gitlab.com"
        assert result[0].settings["gitlab_server_url"] == ""


def _refusals(caplog, account) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.getMessage() == f"Refused sign-in for service account pk={account.pk}"
    ]


@pytest.mark.django_db
class TestAccountAdapterPreLogin:
    """No flow signs a service account in: it gets no email code, and ``pre_login`` refuses the others."""

    def test_no_email_code_is_sent_for_a_service_account(self, client, service_account):
        EmailAddress.objects.create(user=service_account, email="rt@example.com", verified=True, primary=True)

        client.post(reverse("account_request_login_code"), {"email": "rt@example.com"})

        assert mail.outbox == []

    def test_passkey_sign_in_is_refused(self, client, service_account, caplog):
        from allauth.mfa.models import Authenticator

        passkey = Authenticator.objects.create(
            user=service_account, type=Authenticator.Type.WEBAUTHN, data={"name": "RT key", "credential": {}}
        )

        with (
            patch("allauth.mfa.webauthn.forms.LoginWebAuthnForm.clean_credential", return_value=passkey),
            caplog.at_level(logging.WARNING, logger="accounts.adapter"),
        ):
            response = client.post(reverse("mfa_login_webauthn"), {"credential": '{"id": "rt-key"}'})

        assert response.status_code == 302
        assert response.url == reverse("account_login")
        assert "_auth_user_id" not in client.session
        assert len(_refusals(caplog, service_account)) == 1
        assert "This account can't sign in." in [str(message) for message in get_messages(response.wsgi_request)]

    def test_a_deactivated_users_passkey_is_refused(self, client, member_user):
        from allauth.mfa.models import Authenticator

        passkey = Authenticator.objects.create(
            user=member_user, type=Authenticator.Type.WEBAUTHN, data={"name": "Laptop", "credential": {}}
        )
        member_user.is_active = False
        member_user.save(update_fields=["is_active"])

        with patch("allauth.mfa.webauthn.forms.LoginWebAuthnForm.clean_credential", return_value=passkey):
            response = client.post(reverse("mfa_login_webauthn"), {"credential": '{"id": "laptop"}'})

        assert response.url == reverse("account_login")
        assert "_auth_user_id" not in client.session

    def test_a_person_still_signs_in_by_email_code(self, client, member_user, caplog):
        EmailAddress.objects.create(user=member_user, email=member_user.email, verified=True, primary=True)

        response = sign_in_by_code(client, member_user.email)

        assert client.session["_auth_user_id"] == str(member_user.pk)
        assert response.url == "/dashboard/"


@pytest.mark.django_db
class TestAccountAdapterLanguage:
    """Account emails are written in their reader's language, else in the instance default."""

    PT = shipped("core", "accounts")

    def _sent(self, send):
        with allauth_context.request_context(RequestFactory().get("/")), catalog(self.PT, code="pt"):
            send(get_adapter())
        return mail.outbox[-1]

    def _login_code(self, email):
        return self._sent(lambda adapter: adapter.send_mail("account/email/login_code", email, {"code": "123456"}))

    def test_a_code_for_a_portuguese_reader_is_in_portuguese(self, user_in_db):
        choose_language(user_in_db, "pt")

        message = self._login_code("EXISTING@test.com")

        assert message.subject.endswith(self.PT["Your DAIV sign-in code"])
        assert self.PT["Your sign-in code for DAIV is:"] in message.body
        assert '<html lang="pt">' in message.alternatives[0][0]

    def test_a_code_for_a_second_address_is_in_its_owners_language(self, user_in_db):
        choose_language(user_in_db, "pt")
        request = RequestFactory().get("/")
        request.user = user_in_db
        context = {"code": "123456", "reauthentication": True, "request": request}

        message = self._sent(lambda adapter: adapter.send_mail("account/email/login_code", "second@test.com", context))

        assert self.PT["Your sign-in code for DAIV is:"] in message.body

    def test_a_code_for_an_address_no_account_has_is_in_the_instance_default(self, db, portuguese_default):
        message = self._login_code("nobody@test.com")

        assert self.PT["Your sign-in code for DAIV is:"] in message.body

    def test_the_readers_choice_wins_over_the_instance_default(self, user_in_db, portuguese_default):
        choose_language(user_in_db, "en")

        message = self._login_code(user_in_db.email)

        assert "Your sign-in code for DAIV is:" in message.body

    @pytest.mark.parametrize(
        ("prefix", "subject"),
        [
            ("mfa/email/webauthn_added", "A new passkey was added"),
            ("mfa/email/webauthn_removed", "A passkey was removed"),
            ("socialaccount/email/account_connected", "A third-party account was connected"),
            ("socialaccount/email/account_disconnected", "A third-party account was disconnected"),
        ],
    )
    def test_a_portuguese_reader_gets_each_notification_in_portuguese(self, user_in_db, prefix, subject):
        choose_language(user_in_db, "pt")

        message = self._sent(lambda adapter: adapter.send_notification_mail(prefix, user_in_db))

        html = message.alternatives[0][0]
        assert message.subject.endswith(self.PT[subject])
        assert self.PT[subject] in html
        assert subject not in message.body + html
        assert '<html lang="pt">' in html

    def test_the_account_connected_text_is_daivs(self, user_in_db):
        message = self._sent(
            lambda adapter: adapter.send_notification_mail("socialaccount/email/account_connected", user_in_db)
        )

        assert message.body.startswith("Hi, a third-party account was connected to your DAIV account.")
