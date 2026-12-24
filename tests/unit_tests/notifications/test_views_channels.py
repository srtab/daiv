from django.urls import reverse
from django.utils import timezone

import pytest
from bs4 import BeautifulSoup
from notifications.channels.registry import enabled_channels, registered_channels
from notifications.choices import ChannelType
from notifications.models import UserChannelBinding

CONFIGURATION_URL = "/dashboard/configuration/"


@pytest.mark.django_db
class TestUserChannelsView:
    def test_requires_login(self, client):
        response = client.get("/accounts/channels/")
        assert response.status_code in (302, 401)

    def test_renders_email_row_for_authenticated_user(self, member_client, member_user):
        response = member_client.get("/accounts/channels/")
        assert response.status_code == 200
        content = response.content.decode()
        assert "Email" in content
        assert member_user.email in content


@pytest.mark.django_db
@pytest.mark.usefixtures("rocketchat_channel_enabled")
class TestUserChannelsRocketChatRow:
    URL = "/accounts/channels/"

    def test_renders_connect_form_when_no_binding(self, member_client):
        response = member_client.get(self.URL)
        content = response.content.decode()
        assert "Rocket Chat" in content
        assert 'name="username"' in content
        assert "Connect" in content

    def test_username_input_has_aria_label(self, member_client):
        response = member_client.get(self.URL)
        content = response.content.decode()
        assert 'aria-label="Rocket Chat username"' in content

    def test_renders_disconnect_button_when_binding_exists(self, member_client, member_user):
        UserChannelBinding.objects.create(
            user=member_user,
            channel_type=ChannelType.ROCKETCHAT,
            address="alice",
            is_verified=True,
            verified_at=timezone.now(),
        )
        response = member_client.get(self.URL)
        content = response.content.decode()
        assert "Disconnect" in content
        assert "alice" in content


@pytest.mark.django_db
class TestUserChannelsRocketChatDisabled:
    URL = "/accounts/channels/"

    def test_row_hidden_when_rocketchat_disabled(self, member_client):
        response = member_client.get(self.URL)
        assert "Rocket Chat" not in response.content.decode()


def _settings_links(response) -> dict[str, str]:
    """The page's links into Configuration, by their text."""
    page = BeautifulSoup(response.content, "html.parser").find("main")
    return {link.get_text(strip=True): link["href"] for link in page.select(f'a[href^="{CONFIGURATION_URL}"]')}


@pytest.mark.django_db
class TestChannelThatIsOff:
    URL = "/accounts/channels/"

    def test_an_admin_sees_its_name_and_a_link_to_its_settings(self, admin_client):
        response = admin_client.get(self.URL)

        assert "Off for everyone" in response.content.decode()
        assert _settings_links(response) == {
            "Open Rocket Chat settings": reverse("site_configuration", args=["rocketchat"]),
            "Open Telegram settings": reverse("site_configuration", args=["telegram"]),
        }

    def test_every_channel_that_can_be_off_links_to_a_section_that_opens(self, admin_client):
        off = set(registered_channels()) - set(enabled_channels())
        links = _settings_links(admin_client.get(self.URL)).values()

        assert len(links) == len(off) > 0
        assert [admin_client.get(link).status_code for link in links] == [200] * len(off)

    def test_a_member_sees_neither_the_channel_nor_a_link(self, member_client):
        response = member_client.get(self.URL)

        assert [row["channel_type"] for row in response.context["channel_rows"]] == [ChannelType.EMAIL]
        assert "Off for everyone" not in response.content.decode()
        assert _settings_links(response) == {}

    def test_an_admins_old_connection_offers_no_control(self, admin_client, admin_user):
        UserChannelBinding.objects.create(
            user=admin_user, channel_type=ChannelType.ROCKETCHAT, address="alice", is_verified=False
        )
        content = admin_client.get(self.URL).content.decode()

        assert "alice" not in content
        assert reverse("notifications:rocketchat_connect") not in content
        assert reverse("notifications:rocketchat_disconnect") not in content

    def test_a_channel_that_is_on_keeps_its_connect_control(self, admin_client, rocketchat_channel_enabled):
        response = admin_client.get(self.URL)

        assert f'action="{reverse("notifications:rocketchat_connect")}"' in response.content.decode()
        assert list(_settings_links(response)) == ["Open Telegram settings"]
