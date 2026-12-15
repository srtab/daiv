from datetime import time

from django.urls import reverse

import pytest
from mcp_connectors.models import MCPServer

from schedules.models import ScheduledJob
from tests.unit_tests.mcp_connectors.helpers import make_server


def _schedule(user, name, overrides):
    job = ScheduledJob(
        user=user,
        name=name,
        prompt="Do the thing.",
        repos=[{"repo_id": "owner/repo", "ref": ""}],
        frequency="daily",
        time=time(9, 0),
        is_enabled=True,
        mcp_overrides=overrides,
    )
    job.compute_next_run()
    job.save()
    return job


def _server(name="docs", *, status, user=None):
    scope = MCPServer.Visibility.USER if user else MCPServer.Visibility.GLOBAL
    return make_server(name, status=status, scope=scope, user=user)


def _get(client, server):
    return client.get(reverse("schedule_mcp_usage", args=[server.pk]))


@pytest.mark.django_db
class TestMCPServerUsageView:
    def test_on_demand_server_lists_schedules_that_pick_it(self, admin_client, admin_user):
        server = _server(status=MCPServer.Status.ON_DEMAND)
        job = _schedule(admin_user, "Nightly docs", {"docs": "on"})
        _schedule(admin_user, "Unrelated", {"other": "on"})
        _schedule(admin_user, "Switches it off", {"docs": "off"})

        body = _get(admin_client, server).content.decode()

        assert "Picked in" in body
        assert "Nightly docs" in body
        assert reverse("schedule_detail", args=[job.pk]) in body
        assert "Unrelated" not in body
        assert "Switches it off" not in body

    def test_active_server_lists_schedules_that_switch_it_off(self, admin_client, admin_user):
        server = _server(status=MCPServer.Status.ACTIVE)
        _schedule(admin_user, "Quiet run", {"docs": "off"})
        _schedule(admin_user, "Picks it", {"docs": "on"})

        body = _get(admin_client, server).content.decode()

        assert "Switched off in" in body
        assert "Quiet run" in body
        assert "Picks it" not in body

    def test_digit_only_server_name_lists_schedules_that_pick_it(self, admin_client, admin_user):
        server = _server(name="42", status=MCPServer.Status.ON_DEMAND)
        _schedule(admin_user, "Nightly digits", {"42": "on"})

        body = _get(admin_client, server).content.decode()

        assert "Picked in" in body
        assert "Nightly digits" in body

    def test_disabled_server_is_empty(self, admin_client, admin_user):
        server = _server(status=MCPServer.Status.DISABLED)
        _schedule(admin_user, "Nightly docs", {"docs": "on"})

        response = _get(admin_client, server)

        assert response.status_code == 200
        assert response.content == b""

    def test_server_nothing_picks_is_empty(self, admin_client, admin_user):
        server = _server(status=MCPServer.Status.ON_DEMAND)
        _schedule(admin_user, "Unrelated", {"other": "on"})

        assert _get(admin_client, server).content == b""

    def test_member_sees_only_own_schedules(self, member_client, member_user, admin_user):
        server = _server(status=MCPServer.Status.ON_DEMAND)
        _schedule(member_user, "Mine", {"docs": "on"})
        _schedule(admin_user, "Admins", {"docs": "on"})

        body = _get(member_client, server).content.decode()

        assert "Mine" in body
        assert "Admins" not in body

    def test_admin_sees_every_schedule_for_a_global_server(self, admin_client, member_user, admin_user):
        server = _server(status=MCPServer.Status.ON_DEMAND)
        _schedule(member_user, "Members", {"docs": "on"})
        _schedule(admin_user, "Admins", {"docs": "on"})

        body = _get(admin_client, server).content.decode()

        assert "Members" in body
        assert "Admins" in body

    def test_personal_server_counts_only_its_owners_schedules(self, admin_client, member_user, admin_user):
        server = _server(user=member_user, status=MCPServer.Status.ON_DEMAND)
        _schedule(member_user, "Owners", {"docs": "on"})
        _schedule(admin_user, "Admins", {"docs": "on"})

        body = _get(admin_client, server).content.decode()

        assert "Owners" in body
        assert "Admins" not in body

    def test_shadowed_personal_server_is_empty(self, member_client, member_user):
        server = _server(user=member_user, status=MCPServer.Status.ON_DEMAND)
        _server(status=MCPServer.Status.ON_DEMAND)
        _schedule(member_user, "Owners", {"docs": "on"})

        assert _get(member_client, server).content == b""

    def test_personal_server_behind_a_disabled_global_still_lists(self, member_client, member_user):
        server = _server(user=member_user, status=MCPServer.Status.ON_DEMAND)
        _server(status=MCPServer.Status.DISABLED)
        _schedule(member_user, "Owners", {"docs": "on"})

        assert "Owners" in _get(member_client, server).content.decode()

    def test_unviewable_server_is_404(self, member_client, admin_user):
        server = _server(user=admin_user, status=MCPServer.Status.ON_DEMAND)

        assert _get(member_client, server).status_code == 404

    def test_anonymous_is_redirected_to_login(self, client):
        server = _server(status=MCPServer.Status.ON_DEMAND)

        assert _get(client, server).status_code == 302
