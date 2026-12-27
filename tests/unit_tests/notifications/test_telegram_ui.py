from __future__ import annotations

from django.urls import reverse
from django.utils import timezone

import pytest
from notifications.choices import ChannelType
from notifications.models import UserChannelBinding
from notifications.views import ChannelConnect

from tests.unit_tests.notifications.conftest import form_action, settings_links

URL = "/accounts/channels/"

pytestmark = pytest.mark.django_db


class TestDescriptor:
    def test_every_entry_is_a_named_descriptor(self):
        from notifications.views import _CHANNEL_CONNECT

        assert all(isinstance(value, ChannelConnect) for value in _CHANNEL_CONNECT.values())

    def test_rocket_chat_keeps_the_text_input_style(self):
        from notifications.views import _CHANNEL_CONNECT

        row = _CHANNEL_CONNECT[ChannelType.ROCKETCHAT]
        assert row.style == "input"
        assert row.placeholder == "@username"

    def test_telegram_connects_by_link(self):
        from notifications.views import _CHANNEL_CONNECT

        assert _CHANNEL_CONNECT[ChannelType.TELEGRAM].style == "link"


@pytest.mark.usefixtures("telegram_channel_enabled")
class TestTelegramRow:
    def test_renders_a_link_style_connect_button_and_no_text_input(self, member_client):
        # Only email and Telegram are enabled here, and neither takes a typed address, so the
        # username input must be absent from the whole page.
        content = member_client.get(URL).content.decode()
        assert "Telegram" in content
        assert reverse("notifications:telegram_connect") in content
        assert 'name="username"' not in content

    def test_renders_the_disconnect_form_and_the_handle_when_bound(self, member_client, member_user):
        UserChannelBinding.objects.create(
            user=member_user,
            channel_type=ChannelType.TELEGRAM,
            address="555",
            extra_config={"handle": "alice"},
            is_verified=True,
            verified_at=timezone.now(),
        )
        content = member_client.get(URL).content.decode()
        assert reverse("notifications:telegram_disconnect") in content
        assert "Disconnect" in content
        assert "alice" in content

    def test_a_verified_row_offers_no_connect_control(self, member_client, member_user):
        UserChannelBinding.objects.create(
            user=member_user,
            channel_type=ChannelType.TELEGRAM,
            address="555",
            is_verified=True,
            verified_at=timezone.now(),
        )
        content = member_client.get(URL).content.decode()
        assert form_action("notifications:telegram_connect") not in content
        assert form_action("notifications:telegram_disconnect") in content

    def test_an_unverified_row_keeps_a_reachable_connect_control(self, member_client, member_user):
        # unverify_binding leaves the row in place so the page can prompt a reconnect; without a
        # connect control beside Disconnect there is no way back short of deleting the row first.
        UserChannelBinding.objects.create(
            user=member_user,
            channel_type=ChannelType.TELEGRAM,
            address="555",
            extra_config={"handle": "alice"},
            is_verified=False,
        )
        content = member_client.get(URL).content.decode()
        assert "Unverified" in content
        assert form_action("notifications:telegram_connect") in content
        assert form_action("notifications:telegram_disconnect") in content

    def test_an_unverified_row_still_respects_the_connect_ready_gate(
        self, member_client, member_user, site_settings_override
    ):
        site_settings_override(telegram_enabled=True, telegram_bot_username=None)
        UserChannelBinding.objects.create(
            user=member_user, channel_type=ChannelType.TELEGRAM, address="555", is_verified=False
        )
        content = member_client.get(URL).content.decode()
        assert form_action("notifications:telegram_connect") not in content
        assert "Not ready" in content
        assert form_action("notifications:telegram_disconnect") in content

    def test_text_input_channels_are_unchanged(self, member_client, rocketchat_channel_enabled):
        content = member_client.get(URL).content.decode()
        assert 'name="username"' in content
        assert "@username" in content


class TestNotReadyRow:
    def test_the_connect_control_is_hidden_while_the_bot_username_is_blank(self, member_client, site_settings_override):
        # With no derived username the deep link would be https://t.me/?start=… — a dead link.

        site_settings_override(telegram_enabled=True, telegram_bot_username=None)
        content = member_client.get(URL).content.decode()
        assert "Telegram" in content
        assert reverse("notifications:telegram_connect") not in content
        assert "Not ready" in content

    def test_only_an_admin_gets_a_link_to_the_setup_in_place_of_the_message(
        self, admin_client, member_client, site_settings_override
    ):
        site_settings_override(telegram_enabled=True, telegram_bot_username=None)
        message = "Not ready — ask an administrator to finish the Telegram setup."
        as_admin, as_member = admin_client.get(URL), member_client.get(URL)

        assert settings_links(as_admin)["Finish the Telegram setup"] == reverse("site_configuration", args=["telegram"])
        assert message not in as_admin.content.decode()
        assert message in as_member.content.decode()
        assert settings_links(as_member) == {}

    def test_only_an_admin_gets_the_link_beside_a_verified_connection(
        self, admin_client, admin_user, member_client, member_user, site_settings_override
    ):
        site_settings_override(telegram_enabled=True, telegram_bot_username=None)
        for user, chat in ((admin_user, "555"), (member_user, "777")):
            UserChannelBinding.objects.create(
                user=user, channel_type=ChannelType.TELEGRAM, address=chat, is_verified=True, verified_at=timezone.now()
            )
        as_admin, as_member = admin_client.get(URL), member_client.get(URL)

        assert settings_links(as_admin)["Finish the Telegram setup"] == reverse("site_configuration", args=["telegram"])
        assert settings_links(as_member) == {}
        for page in (as_admin, as_member):
            content = page.content.decode()
            assert "Verified" in content
            assert "Not ready" not in content
            assert form_action("notifications:telegram_connect") not in content
            assert form_action("notifications:telegram_disconnect") in content


class TestDisabledChannel:
    def test_the_row_is_absent_when_telegram_is_disabled(self, member_client):
        assert "Telegram" not in member_client.get(URL).content.decode()


@pytest.mark.usefixtures("telegram_channel_enabled")
class TestConnectView:
    def test_redirects_to_the_deep_link_carrying_a_fresh_token(self, member_client, member_user):
        from notifications.telegram.tokens import peek_user_pk

        response = member_client.post(reverse("notifications:telegram_connect"))
        assert response.status_code == 302
        assert response.url.startswith("https://t.me/daiv_bot?start=")
        assert peek_user_pk(response.url.split("start=")[1]) == member_user.pk

    def test_get_is_rejected(self, member_client):
        assert member_client.get(reverse("notifications:telegram_connect")).status_code == 405

    def test_requires_login(self, client):
        assert client.post(reverse("notifications:telegram_connect")).status_code == 302

    def test_the_bot_username_is_percent_encoded_into_the_deep_link(self, member_client, site_settings_override):
        # Only getMe or the env var writes this field, so it is trusted today — quoting removes
        # the assumption rather than relying on it.
        site_settings_override(telegram_enabled=True, telegram_bot_username="ev/il bot")
        response = member_client.post(reverse("notifications:telegram_connect"))
        assert response.url.startswith("https://t.me/ev%2Fil%20bot?start=")

    def test_a_blank_bot_username_flashes_an_error_instead_of_a_dead_link(self, member_client, site_settings_override):
        site_settings_override(telegram_bot_username=None)
        response = member_client.post(reverse("notifications:telegram_connect"))
        assert response.status_code == 302
        assert response.url == URL


class TestConnectViewWhenDisabled:
    def test_404s_when_the_channel_is_disabled(self, member_client):
        assert member_client.post(reverse("notifications:telegram_connect")).status_code == 404


@pytest.mark.usefixtures("telegram_channel_enabled")
class TestDisconnectView:
    def test_deletes_the_binding_and_redirects(self, member_client, member_user):
        UserChannelBinding.objects.create(
            user=member_user,
            channel_type=ChannelType.TELEGRAM,
            address="555",
            is_verified=True,
            verified_at=timezone.now(),
        )
        response = member_client.post(reverse("notifications:telegram_disconnect"))
        assert response.status_code == 302
        assert not UserChannelBinding.objects.filter(user=member_user, channel_type=ChannelType.TELEGRAM).exists()

    def test_requires_login(self, client):
        assert client.post(reverse("notifications:telegram_disconnect")).status_code == 302

    def test_leaves_other_users_bindings_alone(self, member_client, member_user, admin_user):
        UserChannelBinding.objects.create(
            user=admin_user,
            channel_type=ChannelType.TELEGRAM,
            address="777",
            is_verified=True,
            verified_at=timezone.now(),
        )
        member_client.post(reverse("notifications:telegram_disconnect"))
        assert UserChannelBinding.objects.filter(user=admin_user, channel_type=ChannelType.TELEGRAM).exists()
