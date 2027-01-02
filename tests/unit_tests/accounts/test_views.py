import logging
import re
from datetime import UTC, datetime, timedelta
from smtplib import SMTPSenderRefused
from unittest.mock import patch

from django.conf import settings as django_settings
from django.contrib.messages import get_messages
from django.core import mail
from django.db import DatabaseError, IntegrityError
from django.test import Client, TestCase
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from bs4 import BeautifulSoup
from notifications.models import RunAudience
from notifications.needs_you import NeedsYou
from sessions.models import RunStatus

from accounts.models import APIKey, Kind, Role, User
from codebase.base import GitPlatform
from codebase.conf import settings as codebase_settings
from codebase.models import RepositoryAccess, ServiceAccountRepository
from tests.unit_tests.conftest import choose_language, create_passkey, emailed_code, sign_in_by_code, view_tabs
from tests.unit_tests.htmltree import TextByTestId
from tests.unit_tests.sessions.conftest import make_run, subscribe
from tests.unit_tests.translation_stub import catalog, shipped

on_both_sign_in_pages = pytest.mark.parametrize(
    ("url", "field"), [("account_login", "login"), ("account_request_login_code", "email")]
)


@pytest.fixture
def user(db):
    return User.objects.create_user(username="alice", email="alice@test.com", password="testpass123")  # noqa: S106


@pytest.fixture
def other_user(db):
    return User.objects.create_user(username="bob", email="bob@test.com", password="testpass456")  # noqa: S106


@pytest.fixture
def logged_in_client(user):
    client = Client()
    client.force_login(user)
    return client


def _create_api_key(user, name="test-key"):
    gen = APIKey.objects.key_generator
    key, prefix, hashed_key = gen.generate()
    api_key = APIKey.objects.create(user=user, name=name, prefix=prefix, hashed_key=hashed_key)
    return api_key, key


def _submit_form(client, page, form, **values):
    """Post ``form`` of ``page`` as a browser would, with the hidden fields it renders."""
    data = {field["name"]: field.get("value", "") for field in form.select("input[name]")}
    return client.post(form.get("action") or page.request["PATH_INFO"], data | values, follow=True)


def _nav(response, label):
    """The segmented nav named ``label``: each item's text, and whether it is the current one."""
    items = BeautifulSoup(response.content, "html.parser").select(f"nav[aria-label='{label}'] a")
    return [(item.get_text(strip=True), item.has_attr("aria-current")) for item in items]


@pytest.mark.django_db
class TestAPIKeyListView:
    def test_member_sees_only_own_keys(self, logged_in_client, user, other_user):
        _create_api_key(user, name="alice-key")
        _create_api_key(other_user, name="bob-key")

        response = logged_in_client.get(reverse("api_keys"))
        assert response.status_code == 200

        keys = response.context["api_keys"]
        assert len(keys) == 1
        assert keys[0].name == "alice-key"

    def test_a_member_asking_for_everyones_keys_still_gets_their_own_and_no_switch(
        self, logged_in_client, user, other_user
    ):
        _create_api_key(user, name="alice-key")
        _create_api_key(other_user, name="bob-key")

        response = logged_in_client.get(reverse("api_keys"), {"scope": "all"})

        assert [key.name for key in response.context["api_keys"]] == ["alice-key"]
        assert response.context["summary"]["total"] == 1
        assert "bob-key" not in response.content.decode()
        assert _nav(response, "Whose keys") == []

    @pytest.mark.parametrize("query", [{}, {"scope": "mine"}, {"scope": "bogus"}])
    def test_an_admin_lands_on_their_own_keys(self, admin_client, admin_user, other_user, query):
        _create_api_key(admin_user, name="admin-key")
        _create_api_key(other_user, name="bob-key")

        response = admin_client.get(reverse("api_keys"), query)

        assert [key.name for key in response.context["api_keys"]] == ["admin-key"]
        assert _nav(response, "Whose keys") == [("Mine1", True), ("Everyone2", False)]

    def test_an_admin_can_switch_to_everyones_keys_with_their_owners(self, admin_client, admin_user, other_user):
        _create_api_key(admin_user, name="admin-key")
        _create_api_key(other_user, name="bob-key")

        response = admin_client.get(reverse("api_keys"), {"scope": "all"})

        assert _nav(response, "Whose keys") == [("Mine1", False), ("Everyone2", True)]
        soup = BeautifulSoup(response.content, "html.parser")
        owners = {
            row.select_one(".schedule-row__name").get_text(): row.select(".mcp-row__owner span")[-1].get_text()
            for row in soup.select("[data-testid=api-key-row]")
        }
        assert owners == {"admin-key": "You", "bob-key": "bob@test.com"}

    def test_revoke_asks_in_the_readers_language_naming_the_key_as_written(self, logged_in_client, user):
        api_key, _ = _create_api_key(user, name="O'Brien's <key>")
        choose_language(user, "pt")

        with catalog({"Revoke key '%(name)s'?": "Revogar a chave '%(name)s'?"}, code="pt"):
            soup = BeautifulSoup(logged_in_client.get(reverse("api_keys")).content, "html.parser")

        dialog = soup.select_one("[data-testid=api-key-row] dialog")
        assert dialog.h2.get_text() == "Revogar a chave 'O'Brien's <key>'?"
        assert dialog.form["action"] == reverse("api_key_revoke", args=[api_key.pk])
        cancel, revoke = dialog.select("button")
        assert (cancel["formmethod"], cancel.has_attr("autofocus")) == ("dialog", True)
        assert (revoke["type"], revoke.get("formmethod")) == ("submit", None)

    def test_a_revoked_key_has_no_menu(self, logged_in_client, user):
        api_key, _ = _create_api_key(user)
        api_key.revoke()

        row = BeautifulSoup(logged_in_client.get(reverse("api_keys")).content, "html.parser").select_one(
            "[data-testid=api-key-row]"
        )

        assert row.select("button, dialog") == []

    def test_a_portuguese_reader_reads_the_expiry_day_first(self, logged_in_client, user):
        api_key, _ = _create_api_key(user)
        APIKey.objects.filter(pk=api_key.pk).update(expires_at=datetime(2027, 3, 9, 12, 0, tzinfo=UTC))
        choose_language(user, "pt")

        with catalog({}, code="pt"):
            page = logged_in_client.get(reverse("api_keys")).content.decode()

        assert "Expires 09/03/2027" in page


@pytest.mark.django_db
def test_a_portuguese_reader_gets_user_ids_a_script_can_read(logged_in_client, user):
    User.objects.create_user(pk=1234, username="zed", email="zed@test.com")
    choose_language(user, "pt")

    page = logged_in_client.get(reverse("picker_users"), {"q": "zed"}).content.decode()

    assert "addUser({ id: 1234," in page


@pytest.mark.django_db
class TestAPIKeyCreateView:
    def test_create_stores_key_in_session(self, logged_in_client, user):
        response = logged_in_client.post(reverse("api_key_create"), {"name": "my-key"})
        assert response.status_code == 302
        assert response.url == reverse("api_keys")

        api_key = APIKey.objects.get(user=user)
        assert api_key.name == "my-key"
        assert not api_key.revoked

        # The raw key was stored in the session so it can be shown once on the list page.
        session = logged_in_client.session
        assert api_key.prefix in session["new_api_key"]

    def test_create_multiple_keys(self, logged_in_client, user):
        logged_in_client.post(reverse("api_key_create"), {"name": "key-1"})
        logged_in_client.post(reverse("api_key_create"), {"name": "key-2"})

        assert APIKey.objects.filter(user=user).count() == 2

    def test_create_requires_login(self):
        client = Client()
        response = client.post(reverse("api_key_create"), {"name": "my-key"})
        assert response.status_code == 302
        assert "/accounts/login/" in response.url


@pytest.mark.django_db
class TestAPIKeyRevokeView:
    def test_revoke_own_key(self, logged_in_client, user):
        api_key, _ = _create_api_key(user)

        response = logged_in_client.post(reverse("api_key_revoke", kwargs={"pk": api_key.pk}))
        assert response.status_code == 302

        api_key.refresh_from_db()
        assert api_key.revoked

    @pytest.mark.parametrize(
        ("next_url", "lands_on"),
        [
            ("/accounts/api-keys/?scope=all&page=2", "/accounts/api-keys/?scope=all&page=2"),
            ("https://evil.example.com/", "/accounts/api-keys/"),
        ],
    )
    def test_revoke_returns_to_the_list_it_was_asked_from(self, logged_in_client, user, next_url, lands_on):
        api_key, _ = _create_api_key(user)

        response = logged_in_client.post(reverse("api_key_revoke", args=[api_key.pk]), {"next": next_url})

        assert response.url == lands_on

    def test_cannot_revoke_other_users_key(self, logged_in_client, other_user):
        api_key, _ = _create_api_key(other_user, name="bob-key")

        response = logged_in_client.post(reverse("api_key_revoke", kwargs={"pk": api_key.pk}))
        assert response.status_code == 302

        api_key.refresh_from_db()
        assert not api_key.revoked

        msgs = list(get_messages(response.wsgi_request))
        assert any("not found" in str(m).lower() for m in msgs)

    def test_revoke_already_revoked_key(self, logged_in_client, user):
        api_key, _ = _create_api_key(user)
        api_key.revoked = True
        api_key.save(update_fields=["revoked"])

        response = logged_in_client.post(reverse("api_key_revoke", kwargs={"pk": api_key.pk}))
        assert response.status_code == 302

        msgs = list(get_messages(response.wsgi_request))
        assert any("already revoked" in str(m).lower() for m in msgs)

    def test_revoke_requires_login(self, user):
        api_key, _ = _create_api_key(user)

        client = Client()
        response = client.post(reverse("api_key_revoke", kwargs={"pk": api_key.pk}))
        assert response.status_code == 302
        assert "/accounts/login/" in response.url

        api_key.refresh_from_db()
        assert not api_key.revoked


# ---------------------------------------------------------------------------
# User management views
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestUserListView:
    def test_admin_can_list_users(self, admin_client, admin_user, member_user):
        response = admin_client.get(reverse("user_list"))
        assert response.status_code == 200
        assert admin_user in response.context["users"]
        assert member_user in response.context["users"]

    def test_member_gets_403(self, member_client):
        response = member_client.get(reverse("user_list"))
        assert response.status_code == 403

    @pytest.mark.parametrize("open_view", ["user_list", "user_sign_in_settings"])
    def test_the_page_offers_its_two_views_and_creates_accounts_from_the_first(self, admin_client, open_view):
        response = admin_client.get(reverse(open_view))

        assert view_tabs(response, "Users") == [
            ("Users", reverse("user_list"), open_view == "user_list"),
            ("Sign-in", reverse("user_sign_in_settings"), open_view == "user_sign_in_settings"),
        ]
        actions = BeautifulSoup(response.content, "html.parser").select(".page-header__actions a")
        assert [link["href"] for link in actions] == (
            [reverse("service_account_create"), reverse("user_create")] if open_view == "user_list" else []
        )

    def test_each_filter_counts_what_it_lists_under_the_search(
        self, admin_client, admin_user, member_user, service_account
    ):
        assert _nav(admin_client.get(reverse("user_list")), "Kind") == [
            ("All3", True),
            ("Admin1", False),
            ("Member1", False),
            ("Service account1", False),
        ]
        assert _nav(admin_client.get(reverse("user_list"), {"q": "member@", "role": "admin"}), "Kind") == [
            ("All1", False),
            ("Admin0", True),
            ("Member1", False),
            ("Service account0", False),
        ]

    def test_summary_counts_each_state_once(self, admin_client, admin_user, member_user, service_account):
        User.objects.filter(pk=member_user.pk).update(is_active=False)
        User.objects.filter(pk=service_account.pk).update(default_model_failing_since=timezone.now())
        User.objects.create(
            username="service_off",
            name="Off",
            kind=Kind.SERVICE,
            is_active=False,
            default_model_failing_since=timezone.now(),
        )

        summary = admin_client.get(reverse("user_list")).context["summary"]

        assert summary == {"total": 4, "active": 1, "inactive": 2, "cant_run": 1}

    def test_an_invalid_role_keeps_the_search(self, admin_client, admin_user, member_user):
        response = admin_client.get(reverse("user_list"), {"q": "member@", "role": "bogus"})

        assert response.context["search_query"] == "member@"
        assert list(response.context["users"]) == [member_user]

    def test_anonymous_redirected_to_login(self):
        response = Client().get(reverse("user_list"))
        assert response.status_code == 302
        assert "/accounts/login/" in response.url

    def test_search_filters_by_name(self, admin_client, admin_user, member_user):
        member_user.name = "Specific Name"
        member_user.save()
        response = admin_client.get(reverse("user_list"), {"q": "Specific"})
        assert member_user in response.context["users"]
        assert admin_user not in response.context["users"]

    def test_search_filters_by_email(self, admin_client, admin_user, member_user):
        response = admin_client.get(reverse("user_list"), {"q": "member@"})
        assert member_user in response.context["users"]
        assert admin_user not in response.context["users"]

    def test_filter_by_role(self, admin_client, admin_user, member_user):
        response = admin_client.get(reverse("user_list"), {"role": "admin"})
        assert admin_user in response.context["users"]
        assert member_user not in response.context["users"]


@pytest.mark.django_db
class TestUserCreateView:
    def test_renders_breadcrumb(self, admin_client):
        response = admin_client.get(reverse("user_create"))
        assert b'data-testid="app-breadcrumb"' in response.content
        assert b"Users" in response.content
        assert b"New user" in response.content

    def test_admin_can_create_user(self, admin_client):
        response = admin_client.post(
            reverse("user_create"), {"name": "New User", "email": "new@test.com", "role": Role.MEMBER}
        )
        assert response.status_code == 302
        assert response.url == reverse("user_list")
        assert User.objects.filter(email="new@test.com").exists()

    def test_the_email_is_stored_in_lowercase(self, admin_client):
        admin_client.post(reverse("user_create"), {"name": "", "email": "New@Test.com", "role": Role.MEMBER})

        assert User.objects.filter(email="new@test.com").exists()

    def test_member_gets_403(self, member_client):
        response = member_client.post(
            reverse("user_create"), {"name": "New User", "email": "new@test.com", "role": Role.MEMBER}
        )
        assert response.status_code == 403

    def test_duplicate_email_shows_error(self, admin_client, member_user):
        response = admin_client.post(
            reverse("user_create"), {"name": "Dup", "email": member_user.email, "role": Role.MEMBER}
        )
        assert response.status_code == 200
        assert response.context["form"].errors

    def test_created_user_gets_member_role(self, admin_client):
        admin_client.post(reverse("user_create"), {"name": "Default", "email": "default@test.com", "role": Role.MEMBER})
        user = User.objects.get(email="default@test.com")
        assert user.role == Role.MEMBER

    def test_welcome_email_sent(self, admin_client):
        admin_client.post(reverse("user_create"), {"name": "Emailed", "email": "emailed@test.com", "role": Role.MEMBER})
        assert len(mail.outbox) == 1
        assert mail.outbox[0].to == ["emailed@test.com"]
        assert "example.com" in mail.outbox[0].subject

    def test_created_user_has_unusable_password(self, admin_client):
        admin_client.post(reverse("user_create"), {"name": "NoPwd", "email": "nopwd@test.com", "role": Role.MEMBER})
        user = User.objects.get(email="nopwd@test.com")
        assert not user.has_usable_password()

    def test_warning_shown_when_email_fails(self, admin_client):
        with patch("accounts.views.send_welcome_email", return_value=False):
            response = admin_client.post(
                reverse("user_create"), {"name": "NoEmail", "email": "noemail@test.com", "role": Role.MEMBER}
            )
        assert response.status_code == 302
        assert User.objects.filter(email="noemail@test.com").exists()
        msgs = list(get_messages(response.wsgi_request))
        assert any("could not be sent" in str(m) for m in msgs)


@pytest.mark.django_db
class TestUserUpdateView:
    def test_admin_can_update_user(self, admin_client, member_user):
        response = admin_client.post(
            reverse("user_update", kwargs={"pk": member_user.pk}),
            {"name": "Updated", "email": member_user.email, "role": Role.MEMBER, "is_active": "true"},
        )
        assert response.status_code == 302
        member_user.refresh_from_db()
        assert member_user.name == "Updated"

    def test_member_gets_403(self, member_client, admin_user):
        response = member_client.post(
            reverse("user_update", kwargs={"pk": admin_user.pk}),
            {"name": "Hacked", "email": admin_user.email, "role": Role.MEMBER, "is_active": "true"},
        )
        assert response.status_code == 403

    def test_cannot_demote_last_admin(self, admin_client, admin_user):
        response = admin_client.post(
            reverse("user_update", kwargs={"pk": admin_user.pk}),
            {"name": admin_user.name, "email": admin_user.email, "role": Role.MEMBER, "is_active": "true"},
        )
        assert response.status_code == 200
        assert response.context["form"].errors

    def test_can_demote_self_when_other_admin_exists(self, admin_client, admin_user):
        User.objects.create_user(
            username="admin2",
            email="admin2@test.com",
            password="testpass123",  # noqa: S106
            role=Role.ADMIN,
        )
        response = admin_client.post(
            reverse("user_update", kwargs={"pk": admin_user.pk}),
            {"name": admin_user.name, "email": admin_user.email, "role": Role.MEMBER, "is_active": "true"},
        )
        assert response.status_code == 302
        admin_user.refresh_from_db()
        assert admin_user.role == Role.MEMBER

    def test_cannot_deactivate_self(self, admin_client, admin_user):
        response = admin_client.post(
            reverse("user_update", kwargs={"pk": admin_user.pk}),
            {"name": admin_user.name, "email": admin_user.email, "role": Role.ADMIN, "is_active": "false"},
        )
        assert response.status_code == 200
        assert response.context["form"].errors

    def test_switching_a_subscriber_off_or_on_pokes_them_and_the_admins_about_a_waiting_question(
        self, admin_client, admin_user, member_user, service_account
    ):
        subscribe(service_account, "acme/api", member_user)
        question = make_run(session_id="rt-question", status=RunStatus.WAITING_INPUT, user=service_account)
        RunAudience.objects.create(run=question, user=member_user)
        url = reverse("user_update", kwargs={"pk": member_user.pk})
        fields = {"name": "Member", "email": member_user.email, "role": Role.MEMBER}

        for is_active in ("false", "true"):
            response, poked = _poked(lambda: admin_client.post(url, fields | {"is_active": is_active}))  # noqa: B023

            assert response.status_code == 302
            assert User.objects.get(pk=member_user.pk).is_active is (is_active == "true")
            assert poked == {member_user.pk, admin_user.pk}

    def test_deleting_and_removing_passkeys_each_ask_in_a_dialog(self, admin_client, member_user):
        passkey = create_passkey(member_user, name="O'Brien's <key>")

        page = admin_client.get(reverse("user_update", args=[member_user.pk]))

        dialogs = BeautifulSoup(page.content, "html.parser").select("main dialog.confirm-dialog")
        assert {dialog.h2.get_text(): dialog.form["action"] for dialog in dialogs} == {
            "Delete member@test.com?": reverse("user_delete", args=[member_user.pk]),
            "Remove all passkeys for member@test.com?": reverse("user_passkeys_reset", args=[member_user.pk]),
            "Remove passkey 'O'Brien's <key>' from member@test.com?": reverse(
                "user_passkey_remove", args=[member_user.pk, passkey.pk]
            ),
        }

    def test_a_rejected_edit_names_the_user_as_stored(self, admin_client, admin_user, member_user):
        User.objects.filter(pk=member_user.pk).update(name="Stored")
        create_passkey(member_user, name="key")

        page = admin_client.post(
            reverse("user_update", args=[member_user.pk]),
            {"name": "Typed", "email": admin_user.email, "role": Role.MEMBER, "is_active": "true"},
        )

        main = BeautifulSoup(page.content, "html.parser").main
        assert [dialog.h2.get_text() for dialog in main.select("dialog.confirm-dialog")] == [
            "Delete Stored?",
            "Remove all passkeys for member@test.com?",
            "Remove passkey 'key' from member@test.com?",
        ]
        assert main.select_one(".page-lede").get_text(strip=True) == "Update member@test.com."
        assert main.select_one("#id_name")["value"] == "Typed"
        assert main.select_one("#id_email")["value"] == admin_user.email

    def test_passkeys_in_context(self, admin_client, member_user):
        create_passkey(member_user, name="alice-key")
        response = admin_client.get(reverse("user_update", kwargs={"pk": member_user.pk}))
        assert response.status_code == 200
        assert "alice-key" in response.content.decode()


@pytest.mark.django_db
class TestUserDeleteView:
    def test_admin_can_delete_user(self, admin_client, member_user):
        response = admin_client.post(reverse("user_delete", kwargs={"pk": member_user.pk}))
        assert response.status_code == 302
        assert not User.objects.filter(pk=member_user.pk).exists()

    def test_member_gets_403(self, member_client, admin_user):
        response = member_client.post(reverse("user_delete", kwargs={"pk": admin_user.pk}))
        assert response.status_code == 403

    def test_cannot_delete_self(self, admin_client, admin_user):
        response = admin_client.post(reverse("user_delete", kwargs={"pk": admin_user.pk}))
        assert response.status_code == 302
        assert User.objects.filter(pk=admin_user.pk).exists()
        msgs = list(get_messages(response.wsgi_request))
        assert any("cannot delete your own" in str(m).lower() for m in msgs)

    def test_can_delete_admin_when_other_admin_exists(self, admin_user):
        other_admin = User.objects.create_user(
            username="admin2",
            email="admin2@test.com",
            password="testpass123",  # noqa: S106
            role=Role.ADMIN,
        )
        client = Client()
        client.force_login(other_admin)
        response = client.post(reverse("user_delete", kwargs={"pk": admin_user.pk}))
        assert response.status_code == 302
        assert not User.objects.filter(pk=admin_user.pk).exists()

    def test_cannot_delete_last_admin(self, admin_user):
        other_admin = User.objects.create_user(
            username="admin2",
            email="admin2@test.com",
            password="testpass123",  # noqa: S106
            role=Role.ADMIN,
        )
        client = Client()
        client.force_login(other_admin)
        # Demote other_admin so admin_user is the last admin
        other_admin.role = Role.MEMBER
        other_admin.save()
        # other_admin is now a member, so they get 403 — the permission mixin itself prevents this.
        # The last-admin deletion guard in the view is a safety net for the case where
        # an admin tries to delete themselves (covered by test_cannot_delete_self).
        response = client.post(reverse("user_delete", kwargs={"pk": admin_user.pk}))
        assert response.status_code == 403


@pytest.mark.django_db
class TestPasskeyLogin:
    """Login-page passkey entry point (allauth's LoginView rendering our template)."""

    def test_login_page_shows_passkey_button(self):
        response = Client().get(reverse("account_login"))
        assert response.status_code == 200
        content = response.content.decode()
        assert 'id="passkey_login"' in content
        assert 'id="mfa_login"' in content  # hidden credential form posted by allauth's JS

    def test_passkey_button_is_associated_with_the_credential_form(self):
        # allauth's loginForm() reads the form off `loginBtn.form`; the button sits
        # outside the form, so without form="mfa_login" the click handler dies silently.
        content = Client().get(reverse("account_login")).content.decode()
        button = re.search(r"<button[^>]*\bid=\"passkey_login\"[^>]*>", content)
        assert button is not None
        assert 'form="mfa_login"' in button.group(0)

    def test_email_input_offers_passkey_autofill(self):
        content = Client().get(reverse("account_login")).content.decode()
        email_input = re.search(r"<input[^>]*\bid=\"email\"[^>]*>", content)
        assert email_input is not None
        assert 'autocomplete="email webauthn"' in email_input.group(0)
        assert "accounts/js/login.js" in content

    def test_sign_in_options_are_tagged_for_last_used_tracking(self):
        content = Client().get(reverse("account_login")).content.decode()
        assert 'data-login-method="email"' in content
        assert 'data-login-method="passkey"' in content

    def test_mfa_url_wiring(self):
        assert reverse("mfa_login_webauthn") == "/accounts/mfa/webauthn/login/"
        assert reverse("mfa_list_webauthn") == "/accounts/mfa/webauthn/"
        assert reverse("mfa_add_webauthn") == "/accounts/mfa/webauthn/add/"

    def test_routes_reversed_by_allauth_internals_are_mounted(self):
        # allauth's login pipeline and reauthentication middleware reverse these by
        # name; a missing one is a 500 mid-flow rather than a routing error.
        assert reverse("mfa_authenticate") == "/accounts/mfa/authenticate/"
        assert reverse("mfa_reauthenticate") == "/accounts/mfa/reauthenticate/"
        assert reverse("account_reauthenticate") == "/accounts/reauthenticate/"
        assert reverse("account_request_reauthentication_code") == "/accounts/reauthenticate/code/"
        assert reverse("account_confirm_reauthentication_code") == "/accounts/reauthenticate/code/confirm/"

    def test_passkey_signup_not_mounted(self):
        # Passkey signup stays off: users are created by admins.
        with pytest.raises(NoReverseMatch):
            reverse("mfa_signup_webauthn")

    def test_mfa_index_redirects_to_passkey_list(self, member_client):
        response = member_client.get("/accounts/mfa/")
        assert response.status_code == 302
        assert response.url == reverse("mfa_list_webauthn")

    @pytest.mark.parametrize("with_passkey", [False, True])
    def test_email_code_login_succeeds_for_passkey_owner(self, member_user, with_passkey):
        # Owning a passkey must not block the other ways in: passkeys are an
        # alternative sign-in method here, not a second factor.
        EmailAddress.objects.create(user=member_user, email=member_user.email, verified=True, primary=True)
        if with_passkey:
            create_passkey(member_user)

        response = sign_in_by_code(Client(), member_user.email)

        assert response.status_code == 302
        assert response.url == "/dashboard/"


@pytest.mark.django_db
class TestLogoutPage:
    def test_signing_out_there_names_whose_unsent_text_to_delete(self, logged_in_client, user):
        page = BeautifulSoup(logged_in_client.get(reverse("account_logout")).content, "html.parser")

        assert page.select_one("form[method=post]")["data-signs-out"] == str(user.pk)
        assert page.select_one('script[src*="core/js/unsent-text"]')["data-user-id"] == str(user.pk)

    def test_the_page_it_leads_to_deletes_that_text_as_nobody_is_signed_in(self, logged_in_client):
        landed = logged_in_client.post(reverse("account_logout"), follow=True)

        script = BeautifulSoup(landed.content, "html.parser").select_one('script[src*="core/js/unsent-text"]')
        assert script is not None
        assert not script.has_attr("data-user-id")


@pytest.mark.django_db
class TestConfirmLoginCodePage:
    def test_back_to_sign_in_abandons_the_pending_code(self):
        # While a code is pending, allauth redirects the login page back to this one.
        client = Client(enforce_csrf_checks=True)

        login_page = client.get(reverse("account_login"))
        email_form = BeautifulSoup(login_page.content, "html.parser").select_one('form[data-login-method="email"]')
        confirm_page = _submit_form(client, login_page, email_form, email="typo@test.com")
        assert confirm_page.request["PATH_INFO"] == reverse("account_confirm_login_code")

        back = BeautifulSoup(confirm_page.content, "html.parser").find("button", string="Back to sign in")
        assert back is not None
        landed = _submit_form(client, confirm_page, back.find_parent("form"))

        assert landed.status_code == 200
        assert landed.request["PATH_INFO"] == reverse("account_login")

    def test_back_to_sign_in_spares_the_unsent_text_of_an_expired_sign_in(self):
        client = Client()
        client.post(reverse("account_request_login_code"), {"email": "typo@test.com"})

        page = BeautifulSoup(client.get(reverse("account_confirm_login_code")).content, "html.parser")

        assert page.select_one(f'form[action="{reverse("account_logout")}"]')
        assert not page.select("[data-signs-out]")

    def test_a_code_typed_in_lowercase_signs_in(self):
        user = User.objects.create_user(username="lower", email="lower@test.com", password="x")  # noqa: S106
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        client = Client()
        client.post(reverse("account_request_login_code"), {"email": user.email})
        code = emailed_code()

        field = BeautifulSoup(client.get(reverse("account_confirm_login_code")).content, "html.parser").select_one(
            "input[name=code]"
        )
        client.post(reverse("account_confirm_login_code"), {"code": code.lower()})

        assert (field["inputmode"], field["autocapitalize"]) == ("text", "characters")
        assert field["autocomplete"] == "one-time-code"
        assert client.session["_auth_user_id"] == str(user.pk)


@pytest.mark.django_db
class TestSignInPagesInTheInstanceDefault:
    def test_the_sign_in_page_and_its_passkey_option_read_in_portuguese(self, portuguese_default):
        with catalog(shipped("accounts"), code="pt"):
            page = BeautifulSoup(Client().get(reverse("account_login")).content, "html.parser")

        assert page.html["lang"] == "pt"
        assert page.select_one(".auth-lede").get_text(strip=True) == "Inicie sessão na sua conta"
        assert "Iniciar sessão com uma chave de acesso" in page.select_one("#passkey_login").get_text()

    def test_the_email_code_pages_read_in_portuguese(self, portuguese_default):
        client = Client()

        with catalog(shipped("accounts"), code="pt"):
            request_page = BeautifulSoup(client.get(reverse("account_request_login_code")).content, "html.parser")
            client.post(reverse("account_request_login_code"), {"email": "nobody@test.com"})
            code_page = BeautifulSoup(client.get(reverse("account_confirm_login_code")).content, "html.parser")

        assert request_page.select_one("form button[type=submit]").get_text(strip=True) == (
            "Enviar código de autenticação"
        )
        assert code_page.select_one(".empty-state__title").get_text(strip=True) == "Verifique o seu email"

    def test_a_wrong_code_reads_allauths_error_in_portuguese(self, portuguese_default):
        # Its own address: allauth takes 3 code requests per address a minute, and other tests use member@test.com.
        user = User.objects.create_user(username="wrong-code", email="wrong-code@test.com", password="x")  # noqa: S106
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        client = Client()

        with catalog({"Incorrect code.": "Código incorreto (stub)."}, code="pt"):
            client.post(reverse("account_request_login_code"), {"email": user.email})
            response = client.post(reverse("account_confirm_login_code"), {"code": "AAAA-AAAA"})

        assert response.status_code == 200
        assert "Código incorreto (stub)." in response.content.decode()


@pytest.mark.django_db
class TestPasskeyManagementPages:
    def test_list_requires_login(self):
        response = Client().get(reverse("mfa_list_webauthn"))
        assert response.status_code == 302
        assert reverse("account_login") in response.url

    def test_list_shows_own_passkeys(self, member_client, member_user):
        create_passkey(member_user, name="alice-key")
        response = member_client.get(reverse("mfa_list_webauthn"))
        assert response.status_code == 200
        content = response.content.decode()
        assert "alice-key" in content
        assert reverse("mfa_add_webauthn") in content

    def test_removing_one_asks_in_a_dialog_and_links_the_page_that_asks_without_a_script(
        self, member_client, member_user
    ):
        url = reverse("mfa_remove_webauthn", args=[create_passkey(member_user, name="alice-key").pk])

        soup = BeautifulSoup(member_client.get(reverse("mfa_list_webauthn")).content, "html.parser")

        dialog = soup.select_one("main dialog.confirm-dialog")
        assert (dialog.h2.get_text(), dialog.form["action"]) == ("Remove passkey 'alice-key'?", url)
        assert soup.select_one(f"main a[href='{url}']") is not None

    def test_add_requires_login(self):
        response = Client().get(reverse("mfa_add_webauthn"))
        assert response.status_code == 302

    def test_the_add_pages_script_reads_in_the_readers_language(self, member_client, member_user):
        choose_language(member_user, "pt")
        failed = (
            "Your browser could not create a passkey. Check that you are on a secure (https) connection and try again."
        )
        entries = {failed: "O browser não conseguiu criar uma chave de acesso. Tente de novo numa ligação segura."}

        with (
            patch("allauth.account.internal.flows.reauthentication.is_reauthentication_required", return_value=False),
            catalog(entries, code="pt"),
        ):
            html = member_client.get(reverse("mfa_add_webauthn")).content.decode()

        assert '"O browser não conseguiu criar uma chave de acesso. Tente de novo numa ligação segura.";' in html
        assert failed not in html


@pytest.mark.django_db
class TestPasskeyReauthenticationByCode:
    """A user without a password confirms access with an emailed code before managing passkeys."""

    @pytest.fixture
    def passwordless_user(self, settings):
        # Every test in the process shares allauth's caps on code requests, per address and per IP.
        settings.ACCOUNT_RATE_LIMITS = False
        return User.objects.create_user(username="passwordless", email="passwordless@test.com")

    @pytest.fixture
    def client_signed_in_by_code(self, passwordless_user):
        client = Client()
        sign_in_by_code(client, passwordless_user.email)
        assert client.session["_auth_user_id"] == str(passwordless_user.pk)
        return client

    def _submit(self, client, page, **values):
        form = BeautifulSoup(page.content, "html.parser").select_one("form.panel")
        return _submit_form(client, page, form, **values)

    def _confirm_with_code(self, client, request_page):
        assert request_page.request["PATH_INFO"] == reverse("account_request_reauthentication_code")
        code_page = self._submit(client, request_page)
        assert code_page.request["PATH_INFO"] == reverse("account_confirm_reauthentication_code")
        return self._submit(client, code_page, code=emailed_code())

    def test_adding_resumes_after_the_code(self, client_signed_in_by_code, passwordless_user):
        request_page = client_signed_in_by_code.get(reverse("mfa_add_webauthn"), follow=True)

        landed = self._confirm_with_code(client_signed_in_by_code, request_page)

        assert mail.outbox[-1].to == [passwordless_user.email]
        assert landed.status_code == 200
        assert landed.request["PATH_INFO"] == reverse("mfa_add_webauthn")
        assert 'id="mfa_webauthn_add"' in landed.content.decode()

    def test_a_suspended_removal_resumes_after_the_code(self, client_signed_in_by_code, passwordless_user):
        passkey = create_passkey(passwordless_user)
        request_page = client_signed_in_by_code.post(reverse("mfa_remove_webauthn", args=[passkey.pk]), follow=True)
        assert Authenticator.objects.filter(pk=passkey.pk).exists()

        landed = self._confirm_with_code(client_signed_in_by_code, request_page)

        assert landed.request["PATH_INFO"] == reverse("mfa_list_webauthn")
        assert not Authenticator.objects.filter(pk=passkey.pk).exists()

    def test_a_cancelled_removal_is_not_replayed(self, client_signed_in_by_code, passwordless_user):
        passkey = create_passkey(passwordless_user)
        remove_url = reverse("mfa_remove_webauthn", args=[passkey.pk])
        client_signed_in_by_code.post(remove_url, follow=True)
        client_signed_in_by_code.get(reverse("mfa_list_webauthn"))
        request_page = client_signed_in_by_code.get(remove_url, follow=True)

        landed = self._confirm_with_code(client_signed_in_by_code, request_page)

        assert landed.request["PATH_INFO"] == remove_url
        assert Authenticator.objects.filter(pk=passkey.pk).exists()

    def test_a_wrong_code_does_not_confirm(self, client_signed_in_by_code):
        request_page = client_signed_in_by_code.get(reverse("mfa_add_webauthn"), follow=True)
        code_page = self._submit(client_signed_in_by_code, request_page)

        refused = self._submit(client_signed_in_by_code, code_page, code="AAAA-AAAA")

        page = BeautifulSoup(refused.content, "html.parser")
        assert refused.request["PATH_INFO"] == reverse("account_confirm_reauthentication_code")
        assert page.select_one(".field-error").get_text(strip=True) == "Incorrect code."

    @pytest.mark.parametrize("primary", [True, False], ids=["former primary", "second"])
    def test_the_code_goes_to_no_address_but_the_accounts(self, client_signed_in_by_code, passwordless_user, primary):
        other = f"other-{passwordless_user.email}"
        EmailAddress.objects.create(user=passwordless_user, email=other, verified=True, primary=primary)
        sent = len(mail.outbox)

        request_page = client_signed_in_by_code.get(reverse("mfa_add_webauthn"), follow=True)
        client_signed_in_by_code.post(reverse("account_request_reauthentication_code"), {"recipient": other})

        assert other not in request_page.content.decode()
        assert len(mail.outbox) == sent
        self._submit(client_signed_in_by_code, request_page)
        assert mail.outbox[-1].to == [passwordless_user.email]

    def test_the_added_notice_goes_to_the_accounts_address(self, client_signed_in_by_code, passwordless_user):
        former = f"former-{passwordless_user.email}"
        EmailAddress.objects.create(user=passwordless_user, email=former, verified=True, primary=True)
        request_page = client_signed_in_by_code.get(reverse("mfa_add_webauthn"), follow=True)
        self._confirm_with_code(client_signed_in_by_code, request_page)

        with (
            patch("allauth.mfa.webauthn.forms.auth.parse_registration_response"),
            patch("allauth.mfa.webauthn.forms.auth.complete_registration"),
        ):
            client_signed_in_by_code.post(
                reverse("mfa_add_webauthn"), {"name": "Laptop", "credential": '{"id": "laptop"}'}
            )

        assert Authenticator.objects.filter(user=passwordless_user).count() == 1
        assert mail.outbox[-1].to == [passwordless_user.email]

    def _change_address(self, admin_client, user, email):
        return admin_client.post(
            reverse("user_update", args=[user.pk]),
            {"name": "", "email": email, "role": Role.MEMBER, "is_active": "true"},
        )

    def test_a_code_sent_before_the_address_changed_confirms_nothing(
        self, admin_client, client_signed_in_by_code, passwordless_user
    ):
        new = f"new-{passwordless_user.email}"
        request_page = client_signed_in_by_code.get(reverse("mfa_add_webauthn"), follow=True)
        code_page = self._submit(client_signed_in_by_code, request_page)
        code = emailed_code()
        self._change_address(admin_client, passwordless_user, new)

        refused = self._submit(client_signed_in_by_code, code_page, code=code)

        assert refused.request["PATH_INFO"] == reverse("account_request_reauthentication_code")
        page = refused.content.decode()
        assert "address changed, so that code no longer works" in page
        assert new in page
        assert client_signed_in_by_code.get(reverse("mfa_add_webauthn")).status_code == 302
        landed = self._confirm_with_code(client_signed_in_by_code, refused)
        assert mail.outbox[-1].to == [new]
        assert landed.request["PATH_INFO"] == reverse("mfa_add_webauthn")

    def test_a_code_sent_before_the_address_changed_signs_no_one_in(self, admin_client, passwordless_user):
        old = passwordless_user.email
        client = Client()
        client.post(reverse("account_request_login_code"), {"email": old})
        code = emailed_code()
        self._change_address(admin_client, passwordless_user, f"new-{old}")

        response = client.post(reverse("account_confirm_login_code"), {"code": code})

        assert response.url == reverse("account_request_login_code")
        assert "_auth_user_id" not in client.session
        assert not any("address changed" in str(message) for message in get_messages(response.wsgi_request))

    def test_a_replaced_address_is_answered_like_one_without_an_account(self, admin_client, passwordless_user):
        old = passwordless_user.email
        known, unknown = Client(), Client()
        known.post(reverse("account_request_login_code"), {"email": old})
        unknown.post(reverse("account_request_login_code"), {"email": "nobody@test.com"})
        self._change_address(admin_client, passwordless_user, f"new-{old}")

        for client in (known, unknown):
            response = client.post(reverse("account_confirm_login_code"), {"code": "WRONG"})
            assert response.status_code == 200
            assert response.context["form"].errors == {"code": ["Incorrect code."]}

    def test_a_code_still_works_after_an_edit_that_keeps_the_address(self, admin_client, passwordless_user):
        client = Client()
        client.post(reverse("account_request_login_code"), {"email": passwordless_user.email.upper()})
        self._change_address(admin_client, passwordless_user, passwordless_user.email.title())

        client.post(reverse("account_confirm_login_code"), {"code": emailed_code()})

        assert client.session["_auth_user_id"] == str(passwordless_user.pk)

    def test_a_code_that_cannot_be_emailed_says_so_and_can_be_retried(
        self, client_signed_in_by_code, passwordless_user, caplog
    ):
        passkey = create_passkey(passwordless_user)
        remove_url = reverse("mfa_remove_webauthn", args=[passkey.pk])
        request_page = client_signed_in_by_code.post(remove_url, follow=True)

        with (
            patch("django.core.mail.backends.locmem.EmailBackend.send_messages", side_effect=ConnectionRefusedError),
            caplog.at_level(logging.ERROR, logger="accounts.views"),
        ):
            failed = self._submit(client_signed_in_by_code, request_page)

        notice = BeautifulSoup(failed.content, "html.parser").select_one("form .notice--fail")
        assert failed.status_code == 200
        assert notice.get_text(strip=True).startswith("DAIV couldn't send the code.")
        assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
            (logging.ERROR, f"Failed to email user pk={passwordless_user.pk} a code to confirm access")
        ]
        self._confirm_with_code(client_signed_in_by_code, failed)
        assert not Authenticator.objects.filter(pk=passkey.pk).exists()

    @pytest.mark.parametrize("known", [True, False], ids=["an account's", "no one's"])
    @on_both_sign_in_pages
    def test_a_sign_in_code_that_cannot_be_emailed_says_so_for_any_address(
        self, passwordless_user, url, field, known, caplog
    ):
        client = Client()
        address = passwordless_user.email if known else "nobody@test.com"
        backend = "django.core.mail.backends.locmem.EmailBackend"

        with (
            patch(f"{backend}.open", side_effect=ConnectionRefusedError),
            patch(f"{backend}.send_messages", side_effect=ConnectionRefusedError),
            caplog.at_level(logging.ERROR, logger="accounts.views"),
        ):
            response = client.post(reverse(url), {field: address, "next": "/dashboard/sessions/"}, follow=True)

        assert response.redirect_chain == [(f"{reverse('account_login')}?next=%2Fdashboard%2Fsessions%2F", 302)]
        assert [str(message) for message in response.context["messages"]] == [
            "DAIV couldn't send the code. Try again later, or ask an admin to check DAIV's email settings."
        ]
        assert [record.levelno for record in caplog.records if record.name == "accounts.views"] == [logging.ERROR]
        sign_in_by_code(client, passwordless_user.email)
        assert client.session["_auth_user_id"] == str(passwordless_user.pk)

    @on_both_sign_in_pages
    def test_a_refused_sign_in_code_does_not_tell_which_addresses_have_an_account(
        self, passwordless_user, url, field, caplog
    ):
        def answer(address):
            client = Client()
            response = client.post(reverse(url), {field: address, "next": "/dashboard/sessions/"}, follow=True)
            shown = [str(message).replace(address, "") for message in response.context["messages"]]
            refused = client.post(reverse("account_confirm_login_code"), {"code": "WRONG"})
            return response.redirect_chain, shown, refused.status_code

        with (
            patch(
                "django.core.mail.backends.locmem.EmailBackend.send_messages",
                side_effect=SMTPSenderRefused(530, b"Authentication required", "noreply@daiv.dev"),
            ),
            caplog.at_level(logging.ERROR, logger="accounts.adapter"),
        ):
            known, unknown = answer(passwordless_user.email), answer("nobody@test.com")

        assert known == unknown
        assert known[0] == [(f"{reverse('account_confirm_login_code')}?next=%2Fdashboard%2Fsessions%2F", 302)]
        assert [record.getMessage() for record in caplog.records if record.name == "accounts.adapter"] == [
            f"Failed to email a sign-in code to user pk={passwordless_user.pk}"
        ]

    def test_a_mail_server_that_never_answers_holds_the_sign_in_page_for_seconds_only(self):
        assert 0 < django_settings.EMAIL_TIMEOUT <= 30

    def test_a_user_deactivated_after_the_code_was_sent_is_refused(self, passwordless_user):
        client = Client()
        client.post(reverse("account_request_login_code"), {"email": passwordless_user.email})
        User.objects.filter(pk=passwordless_user.pk).update(is_active=False)

        response = client.post(reverse("account_confirm_login_code"), {"code": emailed_code()})

        assert response.url == reverse("account_login")
        assert "_auth_user_id" not in client.session

    @on_both_sign_in_pages
    def test_a_deactivated_user_gets_no_code(self, passwordless_user, url, field):
        User.objects.filter(pk=passwordless_user.pk).update(is_active=False)

        Client().post(reverse(url), {field: passwordless_user.email})

        assert mail.outbox == []

    def test_the_code_field_lets_phones_type_letters(self, client_signed_in_by_code):
        request_page = client_signed_in_by_code.get(reverse("mfa_add_webauthn"), follow=True)
        code_page = self._submit(client_signed_in_by_code, request_page)

        field = BeautifulSoup(code_page.content, "html.parser").select_one("input[name=code]")

        assert (field["inputmode"], field["autocapitalize"]) == ("text", "characters")

    def test_the_email_says_what_the_code_confirms(self, client_signed_in_by_code):
        sign_in = mail.outbox[-1]
        request_page = client_signed_in_by_code.get(reverse("mfa_add_webauthn"), follow=True)
        self._submit(client_signed_in_by_code, request_page)
        confirm = mail.outbox[-1]

        for body in (confirm.body, confirm.alternatives[0][0]):
            assert "to confirm it's you" in body.replace("&#x27;", "'")
            assert "safely ignore" not in body
        for body in (sign_in.body, sign_in.alternatives[0][0]):
            assert "to complete sign-in" in body
            assert "safely ignore" in body

    def test_an_address_the_platform_reported_unconfirmed_needs_a_sign_in_by_code(self, passwordless_user):
        address = EmailAddress.objects.create(user=passwordless_user, email=passwordless_user.email, primary=True)
        client = Client()
        client.force_login(passwordless_user)

        client.get(reverse("account_request_reauthentication_code"))
        address.refresh_from_db()
        assert not address.verified
        assert client.get(reverse("mfa_add_webauthn")).url == reverse("mfa_index")

        client = Client()
        sign_in_by_code(client, passwordless_user.email)
        assert client.get(reverse("mfa_add_webauthn")).url.startswith(reverse("account_request_reauthentication_code"))

    def test_an_address_left_on_its_former_account_moves_to_the_users(self, passwordless_user, member_user):
        EmailAddress.objects.create(user=member_user, email=passwordless_user.email, verified=True, primary=True)
        client = Client()
        client.force_login(passwordless_user)
        request_page = client.get(reverse("mfa_add_webauthn"), follow=True)

        landed = self._confirm_with_code(client, request_page)

        assert landed.request["PATH_INFO"] == reverse("mfa_add_webauthn")
        assert EmailAddress.objects.get(email=passwordless_user.email).user == passwordless_user

    @on_both_sign_in_pages
    def test_a_leftover_address_signs_in_the_user_who_has_it_now(self, passwordless_user, member_user, url, field):
        EmailAddress.objects.create(user=member_user, email=passwordless_user.email, verified=True, primary=True)
        client = Client()

        client.post(reverse(url), {field: passwordless_user.email})
        client.post(reverse("account_confirm_login_code"), {"code": emailed_code()})

        assert client.session["_auth_user_id"] == str(passwordless_user.pk)

    @on_both_sign_in_pages
    def test_an_address_that_is_not_the_accounts_gets_no_code(self, passwordless_user, url, field):
        EmailAddress.objects.create(user=passwordless_user, email="former@test.com", verified=True)

        Client().post(reverse(url), {field: "former@test.com"})

        assert mail.outbox == []

    def test_after_an_admin_changes_the_address_codes_go_only_to_the_new_one(
        self, admin_client, client_signed_in_by_code, passwordless_user
    ):
        old, new = passwordless_user.email, f"new-{passwordless_user.email}"
        client_signed_in_by_code.get(reverse("mfa_add_webauthn"))
        EmailAddress.objects.create(user=passwordless_user, email=f"second-{old}", verified=True)
        assert EmailAddress.objects.filter(email=old, verified=True).exists()

        self._change_address(admin_client, passwordless_user, new)

        assert not EmailAddress.objects.filter(user=passwordless_user).exists()
        request_page = client_signed_in_by_code.get(reverse("mfa_add_webauthn"), follow=True)
        self._submit(client_signed_in_by_code, request_page)
        assert mail.outbox[-1].to == [new]
        assert set(EmailAddress.objects.filter(user=passwordless_user).values_list("email", flat=True)) == {new}
        sent = len(mail.outbox)
        Client().post(reverse("account_request_login_code"), {"email": old})
        assert len(mail.outbox) == sent

    def test_an_address_an_admin_typed_in_capitals_signs_in(self, admin_client, passwordless_user):
        self._change_address(admin_client, passwordless_user, "New@Test.com")

        Client().post(reverse("account_request_login_code"), {"email": "New@Test.com"})

        assert mail.outbox[-1].to == ["new@test.com"]

    def test_the_new_address_is_not_kept_when_the_old_one_cannot_be_dropped(self, admin_client, passwordless_user):
        old = passwordless_user.email
        EmailAddress.objects.create(user=passwordless_user, email=old, verified=True, primary=True)
        admin_client.raise_request_exception = False

        with patch("django.db.models.query.QuerySet.delete", side_effect=DatabaseError):
            response = self._change_address(admin_client, passwordless_user, f"new-{old}")

        passwordless_user.refresh_from_db()
        assert response.status_code == 500
        assert passwordless_user.email == old


@pytest.mark.django_db
class TestUserPasskeyRemoveView:
    def test_admin_removes_user_passkey(self, admin_client, member_user):
        passkey = create_passkey(member_user, name="alice-key")
        response = admin_client.post(reverse("user_passkey_remove", args=[member_user.pk, passkey.pk]))
        assert response.status_code == 302
        assert not Authenticator.objects.filter(pk=passkey.pk).exists()
        # The passkey owner — not the admin — is notified, and the email names the key.
        assert len(mail.outbox) == 1
        assert mail.outbox[0].to == [member_user.email]
        assert "alice-key" in mail.outbox[0].body

    def test_removal_scoped_to_target_user(self, admin_client, admin_user, member_user):
        # An authenticator of another user cannot be deleted via the wrong user URL.
        passkey = create_passkey(member_user, name="alice-key")
        response = admin_client.post(reverse("user_passkey_remove", args=[admin_user.pk, passkey.pk]))
        assert response.status_code == 404
        assert Authenticator.objects.filter(pk=passkey.pk).exists()

    def test_non_admin_cannot_remove(self, member_client, member_user):
        passkey = create_passkey(member_user, name="alice-key")
        response = member_client.post(reverse("user_passkey_remove", args=[member_user.pk, passkey.pk]))
        assert response.status_code == 403
        assert Authenticator.objects.filter(pk=passkey.pk).exists()


@pytest.mark.django_db
class TestUserPasskeysResetView:
    def test_admin_resets_all_user_passkeys(self, admin_client, member_user):
        create_passkey(member_user, name="key-1")
        create_passkey(member_user, name="key-2")
        response = admin_client.post(reverse("user_passkeys_reset", args=[member_user.pk]))
        assert response.status_code == 302
        assert not Authenticator.objects.filter(user=member_user).exists()
        # One email per removed key, each naming the key it covers.
        assert len(mail.outbox) == 2
        bodies = "\n".join(message.body for message in mail.outbox)
        assert "key-1" in bodies
        assert "key-2" in bodies

    def test_removal_signal_carries_the_passkey_owner(self, admin_client, member_user):
        # allauth's delete_and_cleanup would report the acting admin here.
        from allauth.mfa import signals

        received = []

        def receiver(sender, user, **kwargs):
            received.append(user)

        signals.authenticator_removed.connect(receiver, weak=False)
        try:
            create_passkey(member_user)
            admin_client.post(reverse("user_passkeys_reset", args=[member_user.pk]))
        finally:
            signals.authenticator_removed.disconnect(receiver)
        assert received == [member_user]

    def test_reset_with_no_passkeys_sends_no_email(self, admin_client, member_user):
        response = admin_client.post(reverse("user_passkeys_reset", args=[member_user.pk]))
        assert response.status_code == 302
        assert len(mail.outbox) == 0

    def test_member_gets_403(self, member_client, admin_user):
        response = member_client.post(reverse("user_passkeys_reset", args=[admin_user.pk]))
        assert response.status_code == 403


def _page_text(response) -> str:
    """The response's text, tags stripped and whitespace collapsed, with no space left before punctuation."""
    text = " ".join(re.sub(r"<[^>]+>", " ", response.content.decode()).split())
    return re.sub(r" ([?.,])", r"\1", text)


def _user_rows(response) -> dict[str, str]:
    """Each users-list row's text, keyed by its first word."""
    return {text.split(" ")[0]: text for text in TextByTestId.of(response.content.decode(), "user-row")}


@pytest.mark.django_db
class TestServiceAccountCreateView:
    def test_page_asks_for_a_name_only(self, admin_client):
        response = admin_client.get(reverse("service_account_create"))

        html = response.content.decode()
        assert response.status_code == 200
        assert 'name="name"' in html
        assert 'name="email"' not in html
        assert 'name="role"' not in html
        assert 'placeholder="Name this service account"' in html
        text = _page_text(response)
        assert "Users › Create service account" in text
        assert "Name it after the integration, such as RT." in text
        assert response.context["nav_active_section"] == "users"

    def test_creates_a_service_account_without_email_role_password_or_mail(self, admin_client):
        response = admin_client.post(reverse("service_account_create"), {"name": "RT"})

        account = User.objects.service_accounts().get()
        assert response.status_code == 302
        assert response.url == reverse("service_account_detail", args=[account.pk])
        assert account.name == "RT"
        assert account.email is None
        assert account.role == Role.MEMBER
        assert not account.has_usable_password()
        assert account.username.startswith("service_")
        assert mail.outbox == []

    def test_its_page_shows_the_creation_notice_once(self, admin_client):
        response = admin_client.post(reverse("service_account_create"), {"name": "RT"}, follow=True)

        assert 'data-testid="service-account-created"' in response.content.decode()
        assert (
            'Service account "RT" created. Add the repositories it may work on, then create an API key for the '
            "integration."
        ) in _page_text(response)
        again = admin_client.get(response.redirect_chain[-1][0])
        assert 'data-testid="service-account-created"' not in again.content.decode()

    def test_name_is_stripped(self, admin_client):
        admin_client.post(reverse("service_account_create"), {"name": "  RT  "})

        assert User.objects.service_accounts().get().name == "RT"

    @pytest.mark.parametrize("name", ["", "   "])
    def test_empty_name_is_refused(self, admin_client, name):
        response = admin_client.post(reverse("service_account_create"), {"name": name})

        assert response.status_code == 200
        assert "Enter a name." in _page_text(response)
        assert not User.objects.service_accounts().exists()

    @pytest.mark.parametrize("name", ["RT", "rt", " rT "])
    def test_another_service_accounts_name_is_refused_ignoring_case(self, admin_client, service_account, name):
        response = admin_client.post(reverse("service_account_create"), {"name": name})

        assert response.status_code == 200
        assert "Another service account is named RT." in _page_text(response)
        assert User.objects.service_accounts().count() == 1

    def test_a_lost_race_is_answered_as_a_duplicate(self, admin_client, service_account):
        with patch("accounts.forms.ServiceAccountNameForm.clean_name", lambda form: form.cleaned_data["name"]):
            response = admin_client.post(reverse("service_account_create"), {"name": "rt"})

        assert response.status_code == 200
        assert "Another service account is named RT." in _page_text(response)
        assert User.objects.service_accounts().count() == 1

    def test_a_second_service_account_under_another_name(self, admin_client, service_account):
        admin_client.post(reverse("service_account_create"), {"name": "Jira sync"})

        assert sorted(User.objects.service_accounts().values_list("name", "email")) == [
            ("Jira sync", None),
            ("RT", None),
        ]


@pytest.mark.django_db
class TestServiceAccountRoutesRefuseMembers:
    @pytest.mark.parametrize(
        ("method", "url_name", "kwargs"),
        [
            ("get", "service_account_create", {}),
            ("post", "service_account_create", {}),
            ("post", "service_account_api_key_create", {"pk": "account"}),
            ("post", "service_account_api_key_revoke", {"pk": "account", "key_pk": "key"}),
            ("get", "user_update", {"pk": "account"}),
            ("post", "user_update", {"pk": "account"}),
            ("get", "user_delete", {"pk": "account"}),
            ("post", "user_delete", {"pk": "account"}),
        ],
    )
    def test_member_gets_403(self, member_client, service_account, method, url_name, kwargs):
        api_key, _ = _create_api_key(service_account)
        ids = {"account": service_account.pk, "key": api_key.pk}
        url = reverse(url_name, kwargs={name: ids[value] for name, value in kwargs.items()})

        response = getattr(member_client, method)(url, {"name": "Jira sync", "role": Role.ADMIN})

        assert response.status_code == 403
        assert User.objects.filter(pk=service_account.pk, name="RT", role=Role.MEMBER).exists()
        assert APIKey.objects.filter(user=service_account).count() == 1


@pytest.mark.django_db
class TestUserCreateViewNeedsAnEmail:
    def test_a_person_without_an_email_is_refused(self, admin_client):
        response = admin_client.post(reverse("user_create"), {"name": "No Email", "email": "", "role": Role.MEMBER})

        assert response.status_code == 200
        assert "email" in response.context["form"].errors
        assert not User.objects.filter(name="No Email").exists()
        assert mail.outbox == []


@pytest.mark.django_db
class TestUserListViewServiceAccounts:
    def test_header_offers_create_service_account_beside_create_user(self, admin_client):
        html = admin_client.get(reverse("user_list")).content.decode()

        assert "Manage who has access to DAIV, and the service accounts integrations run as." in html
        secondary = html.index(f'href="{reverse("service_account_create")}" class="btn-secondary"')
        accent = html.index(f'href="{reverse("user_create")}" class="btn-accent"')
        assert secondary < accent

    def test_service_account_row_shows_its_kind_keys_and_creation_date(
        self, admin_client, member_user, service_account
    ):
        _create_api_key(service_account)

        response = admin_client.get(reverse("user_list"))

        rows = _user_rows(response)
        created = service_account.date_joined.strftime("%b %-d, %Y")
        assert rows["RT"] == f"RT No repositories · 1 API key · Created {created} Service account Active Manage"
        assert "Member" not in rows["RT"]
        assert "None" not in rows["RT"]
        assert f'href="{reverse("service_account_detail", args=[service_account.pk])}"' in response.content.decode()
        assert rows["ME"] == "ME member@test.com Joined 0 minutes ago Member Active Edit"

    def test_key_count_counts_only_keys_that_still_work(self, admin_client, service_account):
        _create_api_key(service_account, name="working")
        _create_api_key(service_account, name="never")
        revoked, _ = _create_api_key(service_account, name="revoked")
        expired, _ = _create_api_key(service_account, name="expired")
        APIKey.objects.filter(pk=revoked.pk).update(revoked=True)
        APIKey.objects.filter(pk=expired.pk).update(expires_at=timezone.now() - timedelta(days=1))

        assert "2 API keys" in _user_rows(admin_client.get(reverse("user_list")))["RT"]

    def test_service_account_with_no_usable_key(self, admin_client, service_account):
        assert "No API keys" in _user_rows(admin_client.get(reverse("user_list")))["RT"]

    def test_inactive_service_account_shows_inactive(self, admin_client, service_account):
        service_account.is_active = False
        service_account.save(update_fields=["is_active"])

        assert _user_rows(admin_client.get(reverse("user_list")))["RT"].endswith("Service account Inactive Manage")

    @pytest.mark.parametrize(
        ("is_active", "expected"),
        [(True, "Service account Can't run Manage"), (False, "Service account Inactive Manage")],
    )
    def test_a_failing_default_model_shows_cant_run_only_while_active(
        self, admin_client, service_account, is_active, expected
    ):
        User.objects.filter(pk=service_account.pk).update(
            is_active=is_active, default_agent_model="off:model-x", default_model_failing_since=timezone.now()
        )

        assert _user_rows(admin_client.get(reverse("user_list")))["RT"].endswith(expected)

    @pytest.mark.parametrize("expires_in", [timedelta(days=3), timedelta(days=-3)], ids=["expiring", "expired"])
    def test_an_alerting_key_leaves_its_row_active(self, admin_client, service_account, expires_in):
        api_key, _ = _create_api_key(service_account)
        APIKey.objects.filter(pk=api_key.pk).update(expires_at=timezone.now() + expires_in)

        row = _user_rows(admin_client.get(reverse("user_list")))["RT"]

        assert row.startswith("RT No repositories")
        assert row.endswith("Service account Active Manage")

    def test_service_account_filter_lists_only_service_accounts(self, admin_client, admin_user, service_account):
        response = admin_client.get(reverse("user_list"), {"role": "service"})

        assert list(response.context["users"]) == [service_account]

    def test_member_filter_lists_only_people(self, admin_client, admin_user, member_user, service_account):
        response = admin_client.get(reverse("user_list"), {"role": "member"})

        assert list(response.context["users"]) == [member_user]

    def test_service_account_filter_without_service_accounts_offers_to_create_one(self, admin_client, member_user):
        response = admin_client.get(reverse("user_list"), {"role": "service"})

        text = _page_text(response)
        assert "No service accounts yet. Create one for each integration that calls DAIV." in text
        assert text.count("Create service account") == 2

    def test_kind_nav_offers_service_account(self, admin_client):
        html = admin_client.get(reverse("user_list"), {"role": "service"}).content.decode()

        assert 'aria-label="Kind"' in html
        assert re.search(r'href="\?role=service"\s+class="segmented-nav__item" aria-current="page"', html)


@pytest.mark.django_db
class TestUserListViewRepositoryCount:
    def test_each_row_counts_the_repositories_its_list_names_on_this_platform(self, admin_client, service_account):
        jira = User.objects.create(username="service_jira", name="Jira", kind=Kind.SERVICE)
        ops = User.objects.create(username="service_ops", name="Ops", kind=Kind.SERVICE)
        for slug in ("acme/a", "acme/b", "acme/c"):
            ServiceAccountRepository.objects.create(service_account=service_account, provider="gitlab", repo_id=slug)
        ServiceAccountRepository.objects.create(service_account=jira, provider="gitlab", repo_id="acme/a")
        ServiceAccountRepository.objects.create(service_account=ops, provider="github", repo_id="acme/a")
        _create_api_key(service_account)
        _create_api_key(service_account, name="second")

        rows = _user_rows(admin_client.get(reverse("user_list")))

        assert rows["RT"].startswith("RT 3 repositories · 2 API keys · Created")
        assert rows["Jira"].startswith("Jira 1 repository · No API keys · Created")
        assert rows["Ops"].startswith("Ops No repositories · No API keys · Created")


@pytest.mark.django_db
class TestUserUpdateViewServiceAccount:
    def test_get_opens_the_service_accounts_page(self, admin_client, service_account):
        response = admin_client.get(reverse("user_update", args=[service_account.pk]))

        assert response.status_code == 302
        assert response.url == reverse("service_account_detail", args=[service_account.pk])

    def test_post_saves_no_role_or_email(self, admin_client, service_account):
        response = admin_client.post(
            reverse("user_update", args=[service_account.pk]),
            {"name": "Renamed", "email": "x@y.z", "role": Role.ADMIN, "is_active": "true"},
        )

        assert response.status_code == 302
        assert response.url == reverse("service_account_detail", args=[service_account.pk])
        service_account.refresh_from_db()
        assert (service_account.name, service_account.email, service_account.role) == ("RT", None, Role.MEMBER)


@pytest.mark.django_db
class TestUserDeleteViewServiceAccount:
    def test_page_names_the_service_account_and_shows_no_email(self, admin_client, service_account):
        response = admin_client.get(reverse("user_delete", args=[service_account.pk]))

        text = _page_text(response)
        html = response.content.decode()
        assert "Delete service account" in text
        assert (
            "Delete RT? This permanently removes RT, its API keys, its MCP servers, its schedules and its "
            "repository list with its subscribers. Its sessions stay without an owner. Its spend records stay, under "
            "its name."
        ) in text
        assert "None" not in text[text.index("This action cannot be undone.") :]
        assert "Delete user" not in text
        page = reverse("service_account_detail", args=[service_account.pk])
        assert response.context["breadcrumbs"][1] == {"label": "RT", "url": page}
        assert f'href="{page}" class="btn-secondary"' in html

    def test_person_page_is_unchanged(self, admin_client, member_user):
        text = _page_text(admin_client.get(reverse("user_delete", args=[member_user.pk])))

        assert "Delete user" in text
        assert "member@test.com" in text

    def test_delete_removes_its_keys_mcp_servers_and_repository_list(self, admin_client, service_account):
        from mcp_connectors.models import MCPServer

        _create_api_key(service_account)
        ServiceAccountRepository.objects.create(service_account=service_account, provider="gitlab", repo_id="acme/a")
        MCPServer.objects.create(
            name="rt-tickets",
            scope=MCPServer.Visibility.USER,
            user=service_account,
            transport=MCPServer.Transport.HTTP,
            url="https://rt.example.com/mcp",
        )

        response = admin_client.post(reverse("user_delete", args=[service_account.pk]))

        assert response.status_code == 302
        assert not User.objects.filter(pk=service_account.pk).exists()
        assert not APIKey.objects.exists()
        assert not MCPServer.objects.filter(name="rt-tickets").exists()
        assert not ServiceAccountRepository.objects.exists()
        assert [str(message) for message in get_messages(response.wsgi_request)] == ['Service account "RT" deleted.']


@pytest.mark.django_db
class TestServiceAccountAPIKeyCreateView:
    def _create(self, client, account, **data):
        return client.post(
            reverse("service_account_api_key_create", args=[account.pk]), {"name": "RT production", **data}
        )

    def test_creates_a_key_the_service_account_owns(self, admin_client, admin_user, service_account):
        response = self._create(admin_client, service_account)

        page = reverse("service_account_detail", args=[service_account.pk])
        assert response.status_code == 302
        assert response.url == page
        api_key = APIKey.objects.get()
        assert (api_key.user, api_key.name, api_key.expires_at) == (service_account, "RT production", None)
        shown = admin_client.get(page).content.decode()
        assert 'data-testid="new-api-key"' in shown
        assert api_key.prefix in shown
        assert 'data-testid="new-api-key"' not in admin_client.get(page).content.decode()

    @pytest.mark.parametrize("days", [30, 90, 365])
    def test_expiry_choice_sets_when_the_key_expires(self, admin_client, service_account, days):
        before = timezone.now()

        self._create(admin_client, service_account, expires_in=str(days))

        expires_at = APIKey.objects.get().expires_at
        assert before + timedelta(days=days) <= expires_at <= timezone.now() + timedelta(days=days)

    def test_an_unknown_expiry_choice_is_refused(self, admin_client, service_account):
        response = self._create(admin_client, service_account, expires_in="7")

        assert not APIKey.objects.exists()
        assert any("7 is not one of the available choices" in str(m) for m in get_messages(response.wsgi_request))

    def test_a_failed_create_shows_the_api_keys_pages_error(self, admin_client, service_account):
        with patch.object(APIKey.objects, "create", side_effect=IntegrityError):
            response = self._create(admin_client, service_account)

        messages = [str(m) for m in get_messages(response.wsgi_request)]
        assert messages == ["Failed to create API key due to a conflict. Please try again."]
        assert response.url == reverse("service_account_detail", args=[service_account.pk])

    def test_a_person_is_404(self, admin_client, member_user):
        assert self._create(admin_client, member_user).status_code == 404
        assert not APIKey.objects.exists()


@pytest.mark.django_db
class TestServiceAccountAPIKeyRevokeView:
    def test_revokes_its_key_and_keeps_it_listed(self, admin_client, service_account):
        api_key, _ = _create_api_key(service_account, name="RT test")

        response = admin_client.post(
            reverse("service_account_api_key_revoke", args=[service_account.pk, api_key.pk]), follow=True
        )

        api_key.refresh_from_db()
        assert api_key.revoked
        assert "RT test Revoked" in _page_text(response)

    def test_another_accounts_key_is_not_found_as_on_the_api_keys_page(
        self, admin_client, service_account, member_user
    ):
        api_key, _ = _create_api_key(member_user)

        response = admin_client.post(reverse("service_account_api_key_revoke", args=[service_account.pk, api_key.pk]))

        assert response.url == reverse("service_account_detail", args=[service_account.pk])
        assert [str(m) for m in get_messages(response.wsgi_request)] == ["API key not found."]
        api_key.refresh_from_db()
        assert not api_key.revoked


@pytest.mark.django_db
class TestServiceAccountsStayOffPeoplesPages:
    def test_api_keys_page_offers_no_expiry_choice(self, member_client):
        assert 'name="expires_in"' not in member_client.get(reverse("api_keys")).content.decode()

    def test_passkey_reset_is_404_for_a_service_account(self, admin_client, service_account):
        response = admin_client.post(reverse("user_passkeys_reset", args=[service_account.pk]))

        assert response.status_code == 404


@pytest.mark.django_db
class TestServiceAccountSubscriberPickerView:
    @pytest.fixture
    def web_shop(self, service_account, platform):
        return ServiceAccountRepository.objects.create(
            service_account=service_account, provider=platform.value, repo_id="acme/web-shop"
        )

    def _person(self, username: str, name: str, *, level: str | None = None, linked: bool = True) -> User:
        person = User.objects.create_user(username=username, email=f"{username}@test.com", name=name)
        if linked:
            SocialAccount.objects.create(user=person, provider=codebase_settings.CLIENT.value, uid=f"uid-{username}")
        if level is not None:
            RepositoryAccess.objects.create(
                provider=codebase_settings.CLIENT.value,
                uid=f"uid-{username}",
                username=username,
                repo_id="acme/web-shop",
                access_level=level,
                synced_at=timezone.now(),
            )
        return person

    def _pick(self, client, account, **params):
        url = reverse("service_account_subscriber_picker", args=[account.pk])
        return client.get(url, {"repo_id": "acme/web-shop", **params})

    def test_a_one_letter_search_lists_who_may_subscribe_and_greys_who_cant(
        self, admin_client, service_account, web_shop, platform
    ):
        bruno = self._person("bruno", "Bruno Reis", level="read")
        brenda = self._person("brenda", "Brenda Lopes")
        bernardo = self._person("bernardo", "Bernardo Lima", linked=False)

        response = self._pick(admin_client, service_account, q="b")

        assert response.status_code == 200
        soup = BeautifulSoup(response.content, "html.parser")
        rows = {
            " ".join(row.select_one(".sa-pop__name").get_text().split()): row
            for row in soup.select("[data-testid=subscriber-option]")
        }
        assert list(rows) == ["Bernardo Lima", "Brenda Lopes", "Bruno Reis"]
        unlinked = "No GitHub account linked" if platform == GitPlatform.GITHUB else "No GitLab account linked"
        for name, person, why in (
            ("Bernardo Lima", bernardo, unlinked),
            ("Brenda Lopes", brenda, "Can't read acme/web-shop"),
        ):
            row = rows[name]
            assert row["aria-disabled"] == "true"
            assert "@click" not in row.attrs
            reason = soup.find(id=row["aria-describedby"])
            assert reason.get_text(strip=True) == why
            assert f"subscriber-why-{person.pk}" == row["aria-describedby"]
        assert "aria-disabled" not in rows["Bruno Reis"].attrs
        assert f"addSubscriber({{ id: {bruno.pk}," in rows["Bruno Reis"]["@click"]
        assert rows["Bruno Reis"].select_one(".sa-pop__hint").get_text(strip=True) == "bruno@test.com · read-only"

    def test_the_admin_may_find_themself_but_not_the_excluded(
        self, admin_client, admin_user, service_account, web_shop
    ):
        bia = self._person("bia", "Bia Costa", level="write")

        response = self._pick(admin_client, service_account, q="a", exclude=f"{bia.pk},x,²")

        html = response.content.decode()
        assert f"addSubscriber({{ id: {admin_user.pk}," in html
        assert f"id: {bia.pk}," not in html

    def test_caps_results_at_picker_limit(self, admin_client, service_account, web_shop):
        from accounts.views import PICKER_USERS_LIMIT

        User.objects.bulk_create([
            User(username=f"alice{i:02d}", email=f"a{i}@t.com", is_active=True) for i in range(PICKER_USERS_LIMIT + 2)
        ])

        response = self._pick(admin_client, service_account, q="ali")

        soup = BeautifulSoup(response.content, "html.parser")
        assert len(soup.select("[data-testid=subscriber-option]")) == PICKER_USERS_LIMIT

    def test_an_empty_query_lists_nobody(self, admin_client, service_account, web_shop):
        self._person("bia", "Bia Costa", level="write")

        response = self._pick(admin_client, service_account, q="  ")

        assert "No users found." in response.content.decode()

    def test_a_member_is_refused(self, member_client, service_account, web_shop):
        assert self._pick(member_client, service_account, q="b").status_code == 403

    def test_an_unlisted_repository_or_a_person_is_not_found(
        self, admin_client, service_account, member_user, web_shop
    ):
        url = reverse("service_account_subscriber_picker", args=[service_account.pk])

        assert admin_client.get(url, {"repo_id": "acme/infra", "q": "b"}).status_code == 404
        assert self._pick(admin_client, member_user, q="b").status_code == 404


def _poked(change) -> tuple[object, set[int]]:
    """What ``change`` returns, and whose Needs you count it pokes once its transaction commits."""
    with (
        patch("core.ui_events.publisher.notifications_changed") as publish,
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        result = change()
    return result, {c.args[0] for c in publish.call_args_list}


@pytest.mark.django_db
class TestServiceAccountKeyAlertsClear:
    """RT's key "RT production" alerts every active admin: ``admin`` and ``dora``; ``eli`` is an inactive admin."""

    @pytest.fixture
    def admins(self, admin_user):
        User.objects.create_user(username="eli", email="eli@test.com", role=Role.ADMIN, is_active=False)
        return admin_user, User.objects.create_user(username="dora", email="dora@test.com", role=Role.ADMIN)

    @pytest.fixture
    def expiring(self, service_account):
        api_key, _ = _create_api_key(service_account, name="RT production")
        APIKey.objects.filter(pk=api_key.pk).update(expires_at=timezone.now() + timedelta(days=10))
        return api_key

    @staticmethod
    def _listed(admins) -> list[int]:
        return [NeedsYou(admin).count() for admin in admins]

    def test_a_newer_key_keeps_the_item_and_revoking_the_old_one_clears_it_for_every_active_admin(
        self, admin_client, admins, service_account, expiring
    ):
        admin_client.post(
            reverse("service_account_api_key_create", args=[service_account.pk]),
            {"name": "RT production 2027", "expires_in": "365"},
        )
        assert APIKey.objects.filter(user=service_account).count() == 2
        assert self._listed(admins) == [1, 1]

        _, poked = _poked(
            lambda: admin_client.post(reverse("service_account_api_key_revoke", args=[service_account.pk, expiring.pk]))
        )

        assert self._listed(admins) == [0, 0]
        assert poked == {admin.pk for admin in admins}

    def test_revoking_it_from_the_api_keys_page_clears_it_too(self, admin_client, admins, expiring):
        _, poked = _poked(lambda: admin_client.post(reverse("api_key_revoke", args=[expiring.pk])))

        assert self._listed(admins) == [0, 0]
        assert poked == {admin.pk for admin in admins}

    def test_revoking_a_key_that_raises_no_alert_pokes_no_one(self, admin_client, admins, service_account):
        api_key, _ = _create_api_key(service_account, name="RT forever")

        _, poked = _poked(
            lambda: admin_client.post(reverse("service_account_api_key_revoke", args=[service_account.pk, api_key.pk]))
        )

        api_key.refresh_from_db()
        assert api_key.revoked
        assert poked == set()

    def test_deleting_the_account_clears_its_items_for_every_active_admin(
        self, admin_client, admins, service_account, expiring
    ):
        response, poked = _poked(lambda: admin_client.post(reverse("user_delete", args=[service_account.pk])))

        assert response.status_code == 302
        assert not APIKey.objects.exists()
        assert self._listed(admins) == [0, 0]
        assert poked == {admin.pk for admin in admins}

    @pytest.mark.parametrize("inactive_with_an_expiring_key", [False, True], ids=["no-alert", "inactive"])
    def test_deleting_an_account_that_lists_nothing_pokes_no_one(
        self, admin_client, admins, service_account, inactive_with_an_expiring_key
    ):
        if inactive_with_an_expiring_key:
            api_key, _ = _create_api_key(service_account)
            APIKey.objects.filter(pk=api_key.pk).update(expires_at=timezone.now() + timedelta(days=10))
            User.objects.filter(pk=service_account.pk).update(is_active=False)

        response, poked = _poked(lambda: admin_client.post(reverse("user_delete", args=[service_account.pk])))

        assert response.status_code == 302
        assert poked == set()


def _language_select(response):
    return BeautifulSoup(response.content, "html.parser").select_one('select[name="language"]')


def _options(select):
    return [(option["value"], option.get_text(strip=True), option.has_attr("selected")) for option in select("option")]


@pytest.mark.django_db
class TestPreferencesView:
    def test_nothing_saved_selects_the_instance_default_then_lists_each_language(self, member_client):
        select = _language_select(member_client.get(reverse("preferences")))

        assert _options(select) == [
            ("", "Instance default — English", True),
            ("en", "English", False),
            ("pt", "Português (Portugal)", False),
        ]
        assert [option.get("lang") for option in select("option")] == [None, None, "pt"]

    def test_the_default_option_names_the_instance_default_by_its_own_name(
        self, member_client, member_user, portuguese_default
    ):
        choose_language(member_user, "en")

        select = _language_select(member_client.get(reverse("preferences")))

        assert _options(select)[0] == ("", "Instance default — Português (Portugal)", False)
        assert _options(select)[1] == ("en", "English", True)

    def test_a_retired_language_shows_the_instance_default_option_and_pages_follow_it(
        self, member_client, member_user, portuguese_default, caplog
    ):
        choose_language(member_user, "xx")

        response = member_client.get(reverse("preferences"))

        assert [value for value, _label, selected in _options(_language_select(response)) if selected] == [""]
        assert response["Content-Language"] == "pt"
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]

    def test_the_label_is_the_interface_language_not_a_repositorys(self, member_client, member_user):
        choose_language(member_user, "pt")
        entries = {"interface language\x04language": "idioma", "Language": "Linguagem"}

        with catalog(entries, code="pt"):
            response = member_client.get(reverse("preferences"))

        label = BeautifulSoup(response.content, "html.parser").select_one('label[for="id_language"]')
        assert label.get_text(strip=True) == "Idioma"
        assert label.find_parent("h2") is not None

    def test_the_help_line_says_the_agent_keeps_its_language(self, member_client):
        soup = BeautifulSoup(member_client.get(reverse("preferences")).content, "html.parser")

        assert "doesn't change the language the agent replies in" in soup.select_one("#id_language_helptext").text

    def test_saving_portuguese_reloads_the_page_and_its_message_in_portuguese(self, member_client, member_user):
        with catalog({"Preferences saved.": "Preferências guardadas."}, code="pt"):
            response = member_client.post(reverse("preferences"), {"language": "pt"})
            page = member_client.get(response.url)

        member_user.refresh_from_db()
        assert member_user.language == "pt"
        assert response.url == reverse("preferences")
        assert [message.message for message in get_messages(response.wsgi_request)] == ["Preferências guardadas."]
        assert page["Content-Language"] == "pt"
        assert '<html lang="pt"' in page.content.decode()

    def test_after_saving_english_the_next_page_loads_the_english_catalog_first(self, member_client, member_user):
        choose_language(member_user, "pt")
        member_client.post(reverse("preferences"), {"language": "en"})

        soup = BeautifulSoup(member_client.get(reverse("session_list")).content, "html.parser")

        catalog_dir = reverse("javascript-catalog", kwargs={"lang": "en", "version": "v"}).removesuffix("v.js")
        first = soup.head.find("script")
        assert first["src"].startswith(catalog_dir)
        assert not first.has_attr("defer") and not first.has_attr("async")

    def test_saving_the_instance_default_option_clears_the_account_language(self, member_client, member_user):
        choose_language(member_user, "pt")

        member_client.post(reverse("preferences"), {"language": ""})

        member_user.refresh_from_db()
        assert member_user.language == ""

    def test_a_language_daiv_does_not_ship_is_refused_under_the_select(self, member_client, member_user):
        choose_language(member_user, "en")

        response = member_client.post(reverse("preferences"), {"language": "fr"})

        member_user.refresh_from_db()
        assert response.status_code == 200
        assert member_user.language == "en"
        select = _language_select(response)
        assert select["aria-invalid"] == "true"
        assert "field-error" in select.find_next_sibling("p")["class"]

    def test_a_string_without_a_portuguese_entry_shows_its_english_text(self, member_client, member_user):
        choose_language(member_user, "pt")

        with catalog({"Preferences": "Preferências"}, code="pt"):
            soup = BeautifulSoup(member_client.get(reverse("preferences")).content, "html.parser")

        assert soup.select_one("h1.text-2xl").get_text(strip=True) == "Preferências"
        assert soup.select_one(".page-lede").get_text(strip=True) == "Settings that apply only to you."


@pytest.mark.django_db
class TestPreferencesSignIn:
    def test_a_signed_out_visitor_signs_in_by_email_and_lands_back_on_preferences(self, member_user, settings):
        # Other tests in this process request codes for the same address, past allauth's 3 a minute.
        settings.ACCOUNT_RATE_LIMITS = False
        EmailAddress.objects.create(user=member_user, email=member_user.email, verified=True, primary=True)
        client = Client()

        sent_to_sign_in = client.get(reverse("preferences"))
        assert sent_to_sign_in.url == f"{reverse('account_login')}?next={reverse('preferences')}"
        login_page = BeautifulSoup(client.get(sent_to_sign_in.url).content, "html.parser")
        email_form = login_page.select_one('form[data-login-method="email"]')
        data = {field["name"]: field.get("value", "") for field in email_form.select("input[name]")}
        requested = client.post(email_form["action"], {**data, "email": member_user.email})
        confirmed = client.post(requested.url, {"code": emailed_code()})

        assert data["next"] == reverse("preferences")
        assert requested.status_code == 302
        assert confirmed.status_code == 302
        assert confirmed.url == reverse("preferences")
