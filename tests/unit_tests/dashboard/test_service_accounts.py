from datetime import timedelta

from django.utils import timezone

import pytest
from dashboard.service_accounts import ServiceAccountPage
from mcp_connectors.models import MCPServer

from accounts.models import APIKey
from codebase.models import ServiceAccountRepository


def _key(account, name, *, days=None, revoked=False, now=None):
    expires_at = (now or timezone.now()) + timedelta(days=days) if days is not None else None
    key, prefix, hashed = APIKey.objects.key_generator.generate()
    return APIKey.objects.create(
        user=account, name=name, prefix=prefix, hashed_key=hashed, expires_at=expires_at, revoked=revoked
    )


@pytest.mark.django_db
class TestServiceAccountPageKeyRows:
    def test_each_key_gets_the_state_its_expiry_puts_it_in(self, service_account, admin_user):
        now = timezone.now()
        _key(service_account, "never")
        _key(service_account, "dated", days=30, now=now)
        _key(service_account, "expiring", days=14, now=now)
        _key(service_account, "expired", days=-1, now=now)
        _key(service_account, "revoked and expired", days=-1, revoked=True, now=now)

        rows = ServiceAccountPage(service_account, viewer=admin_user, now=now).key_rows()

        states = {row.key.name: (row.state, row.days_left, row.muted) for row in rows}
        assert states == {
            "never": ("never", None, False),
            "dated": ("dated", 30, False),
            "expiring": ("expiring", 14, False),
            "expired": ("expired", 0, True),
            "revoked and expired": ("revoked", 0, True),
        }
        assert rows[-1].key.name == "revoked and expired"

    def test_a_key_moves_from_dated_to_expiring_to_expired(self, service_account, admin_user):
        now = timezone.now()
        _key(service_account, "RT production", days=30, now=now)

        def state(days_later):
            page = ServiceAccountPage(service_account, viewer=admin_user, now=now + timedelta(days=days_later))
            [row] = page.key_rows()
            return row.state, row.days_left

        assert state(0) == ("dated", 30)
        assert state(20) == ("expiring", 10)
        assert state(31) == ("expired", 0)

    def test_lists_only_its_own_keys(self, service_account, member_user, admin_user):
        _key(member_user, "someone else's")

        assert ServiceAccountPage(service_account, viewer=admin_user).key_rows() == []


def _server(account, name="rt-tickets", **fields):
    defaults = {"transport": MCPServer.Transport.HTTP, "url": "https://rt.example.com/mcp"}
    return MCPServer.objects.create(name=name, scope=MCPServer.Visibility.USER, user=account, **defaults | fields)


@pytest.mark.django_db
class TestServiceAccountPageServerRows:
    def test_lists_its_personal_servers_with_status_and_tool_count(self, service_account, member_user, admin_user):
        _server(
            service_account,
            status=MCPServer.Status.ON_DEMAND,
            discovered_tools=[{"name": "search"}, {"name": "comment"}],
            tools_synced_at=timezone.now(),
        )
        _server(member_user, url="https://member.example.com/mcp")

        [row] = ServiceAccountPage(service_account, viewer=admin_user).server_rows()

        assert (row.meta, row.tools_label, row.state.label, row.state.tone) == (
            "rt.example.com/mcp · HTTP",
            "2 tools",
            "On-demand",
            "running",
        )

    def test_a_server_never_synced_says_so(self, service_account, admin_user):
        _server(service_account)

        assert ServiceAccountPage(service_account, viewer=admin_user).server_rows()[0].tools_label == "Not synced"

    def test_a_server_a_global_one_shadows_says_so(self, service_account, admin_user):
        _server(service_account, status=MCPServer.Status.ACTIVE)
        MCPServer.objects.create(
            name="rt-tickets",
            scope=MCPServer.Visibility.GLOBAL,
            transport=MCPServer.Transport.HTTP,
            url="https://global.example.com/mcp",
            status=MCPServer.Status.ACTIVE,
        )

        [row] = ServiceAccountPage(service_account, viewer=admin_user).server_rows()

        assert row.state.label == "Shadowed by global rt-tickets"

    def test_the_url_drops_its_credentials(self, service_account, admin_user):
        _server(service_account, url="https://rt:s3cret@rt.example.com/mcp/")

        [row] = ServiceAccountPage(service_account, viewer=admin_user).server_rows()

        assert row.meta == "rt.example.com/mcp · HTTP"


@pytest.mark.django_db
class TestServiceAccountPageRepositoryRows:
    def test_each_row_carries_its_subscribers_chips_by_name(self, service_account, admin_user, member_user):
        for slug in ("acme/web-shop", "acme/infra"):
            row = ServiceAccountRepository.objects.create(
                service_account=service_account, provider="gitlab", repo_id=slug
            )
            if slug == "acme/web-shop":
                row.subscribers.add(member_user, admin_user)

        rows = ServiceAccountPage(service_account, viewer=admin_user).repository_rows()

        assert [(row.repo_id, [chip["name"] for chip in row.subscribers]) for row in rows] == [
            ("acme/web-shop", ["admin", "member"]),
            ("acme/infra", []),
        ]
        assert [(chip["tag"], chip["warn"]) for chip in rows[0].subscribers] == [("", False), ("can't read now", True)]
