from datetime import time

from django.db import connection
from django.urls import reverse

import pytest
from mcp_connectors.models import MCPServer

from schedules.models import ScheduledJob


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


def _server(name="docs", status=MCPServer.Status.ON_DEMAND, user=None):
    return MCPServer.objects.create(
        name=name,
        status=status,
        scope=MCPServer.Visibility.USER if user else MCPServer.Visibility.GLOBAL,
        user=user,
        transport=MCPServer.Transport.HTTP,
        url=f"https://{name}.test/mcp",
    )


def _get(client, server):
    return client.get(reverse("schedule_mcp_usage", args=[server.pk]))


@pytest.mark.django_db
class TestOverridingMCPServer:
    @pytest.mark.parametrize("value", ["on", "off"])
    def test_finds_a_digit_only_name(self, admin_user, value):
        job = _schedule(admin_user, "Digits", {"42": value})

        assert list(ScheduledJob.objects.overriding_mcp_server("42", value)) == [job]

    def test_skips_another_digit_name_and_a_list_shaped_value(self, admin_user):
        _schedule(admin_user, "Other digits", {"43": "on"})
        _schedule(admin_user, "List", ["off"] * 42 + ["on"])

        assert not ScheduledJob.objects.overriding_mcp_server("42", "on").exists()

    def test_finds_a_dashed_name(self, admin_user):
        job = _schedule(admin_user, "Dashed", {"my-docs": "on", "my": "off"})

        assert list(ScheduledJob.objects.overriding_mcp_server("my-docs", "on")) == [job]


@pytest.mark.parametrize("name", ["42", "my-docs"])
def test_overriding_mcp_server_reads_the_name_as_an_object_key_on_postgresql(name):
    from django.db.backends.postgresql.base import DatabaseWrapper as PostgreSQLWrapper

    postgresql = PostgreSQLWrapper(
        {**connection.settings_dict, "ENGINE": "django.db.backends.postgresql"}, alias="unconnected"
    )

    query = ScheduledJob.objects.overriding_mcp_server(name, "on").query
    sql, params = query.get_compiler(connection=postgresql).as_sql()

    assert "-> %s::text" in sql
    assert name in params


@pytest.mark.django_db
class TestMCPServerUsageView:
    def test_on_demand_server_lists_schedules_that_pick_it(self, admin_client, admin_user):
        server = _server()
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
        server = _server(name="42")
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
        server = _server()
        _schedule(admin_user, "Unrelated", {"other": "on"})

        assert _get(admin_client, server).content == b""

    def test_member_sees_only_own_schedules(self, member_client, member_user, admin_user):
        server = _server()
        _schedule(member_user, "Mine", {"docs": "on"})
        _schedule(admin_user, "Admins", {"docs": "on"})

        body = _get(member_client, server).content.decode()

        assert "Mine" in body
        assert "Admins" not in body

    def test_admin_sees_every_schedule_for_a_global_server(self, admin_client, member_user, admin_user):
        server = _server()
        _schedule(member_user, "Members", {"docs": "on"})
        _schedule(admin_user, "Admins", {"docs": "on"})

        body = _get(admin_client, server).content.decode()

        assert "Members" in body
        assert "Admins" in body

    def test_personal_server_counts_only_its_owners_schedules(self, admin_client, member_user, admin_user):
        server = _server(user=member_user)
        _schedule(member_user, "Owners", {"docs": "on"})
        _schedule(admin_user, "Admins", {"docs": "on"})

        body = _get(admin_client, server).content.decode()

        assert "Owners" in body
        assert "Admins" not in body

    def test_shadowed_personal_server_is_empty(self, member_client, member_user):
        server = _server(user=member_user)
        _server()
        _schedule(member_user, "Owners", {"docs": "on"})

        assert _get(member_client, server).content == b""

    def test_personal_server_behind_a_disabled_global_still_lists(self, member_client, member_user):
        server = _server(user=member_user)
        _server(status=MCPServer.Status.DISABLED)
        _schedule(member_user, "Owners", {"docs": "on"})

        assert "Owners" in _get(member_client, server).content.decode()

    def test_unviewable_server_is_404(self, member_client, admin_user):
        server = _server(user=admin_user)

        assert _get(member_client, server).status_code == 404

    def test_anonymous_is_redirected_to_login(self, client):
        server = _server()

        assert _get(client, server).status_code == 302
