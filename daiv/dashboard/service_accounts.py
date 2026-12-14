from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from django.utils import timezone

from mcp_connectors.listing import ServerList
from mcp_connectors.models import MCPServer

from accounts.models import APIKey

if TYPE_CHECKING:
    from datetime import datetime

    from mcp_connectors.listing import ServerRow

    from accounts.models import User

EXPIRES_SOON_DAYS = 14

KeyState = Literal["revoked", "expired", "expiring", "dated", "never"]


@dataclass(frozen=True)
class KeyRow:
    key: APIKey
    state: KeyState
    days_left: int | None

    @property
    def muted(self) -> bool:
        return self.state in ("revoked", "expired")


class ServiceAccountPage:
    """A service account's page as ``viewer``, an admin, sees it: its keys with their expiry, and its personal MCP
    servers in the rows of the MCP servers page."""

    def __init__(self, account: User, *, viewer: User, now: datetime | None = None):
        self.account = account
        self.viewer = viewer
        self.now = now or timezone.now()

    def context(self) -> dict:
        return {"key_rows": self.key_rows(), "server_rows": self.server_rows()}

    def key_rows(self) -> list[KeyRow]:
        keys = APIKey.objects.filter(user=self.account).order_by("revoked", "-created")
        return [self._key_row(key) for key in keys]

    def _key_row(self, key: APIKey) -> KeyRow:
        days_left = key.days_until_expiry(self.now)
        state: KeyState
        if key.revoked:
            state = "revoked"
        elif days_left is None:
            state = "never"
        elif days_left <= 0:
            state = "expired"
        elif days_left <= EXPIRES_SOON_DAYS:
            state = "expiring"
        else:
            state = "dated"
        return KeyRow(key=key, state=state, days_left=days_left)

    def server_rows(self) -> list[ServerRow]:
        servers = (
            MCPServer.objects
            .filter(scope=MCPServer.Visibility.USER, user=self.account)
            .select_related("user")
            .order_by("name")
        )
        rows = ServerList(self.viewer)
        return [rows.row(server) for server in servers]
