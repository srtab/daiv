from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from django.utils import timezone
from django.utils.translation import gettext as _

from mcp_connectors.listing import ServerList
from mcp_connectors.models import MCPServer
from sessions.models import Session

from accounts.managers import EXPIRES_SOON_DAYS
from accounts.models import APIKey
from accounts.subscribers import RepositorySubscribers
from automation.agent.model_spec import canonical_model_spec
from automation.picker.context import AgentPicker
from automation.picker.defaults import AgentDefault
from codebase.authorization import runnable_repo_ids
from codebase.models import ServiceAccountRepository

if TYPE_CHECKING:
    from datetime import datetime

    from mcp_connectors.listing import ServerRow

    from accounts.models import User

KeyState = Literal["revoked", "expired", "expiring", "dated", "never"]


@dataclass(frozen=True)
class KeyRow:
    key: APIKey
    state: KeyState
    days_left: int | None

    @property
    def muted(self) -> bool:
        return self.state in ("revoked", "expired")


@dataclass(frozen=True)
class RepositoryRow:
    repo_id: str
    reachable: bool
    subscribers: list[dict]


class ServiceAccountPage:
    """A service account's page as ``viewer``, an admin, sees it: its listed repositories, its keys with their expiry,
    its default model and thinking level, and its personal MCP servers in the rows of the MCP servers page."""

    def __init__(self, account: User, *, viewer: User, now: datetime | None = None):
        self.account = account
        self.viewer = viewer
        self.now = now or timezone.now()

    def context(self) -> dict:
        return {
            "repository_rows": self.repository_rows(),
            "key_rows": self.key_rows(),
            "model_picker": self.model_picker(),
            "server_rows": self.server_rows(),
        }

    @property
    def default_model(self) -> str:
        """The account's default model as the picker seeds it, ``provider:model``."""
        return canonical_model_spec(self.account.default_agent_model)

    def model_picker(self) -> AgentPicker:
        """The Model section's picker. Unset, each repository decides, then the site, so it names no model."""
        return AgentPicker(
            model=self.default_model,
            thinking_level=self.account.default_agent_thinking_level,
            default=AgentDefault("use", "", ""),
            default_name=_("Repository or site"),
            default_label=_("Repository or site default"),
            level_varies=True,
            recent_models=Session.objects.recent_agent_models(self.viewer),
            is_admin=self.viewer.is_admin,
            stale=self.account.cant_run,
            field_name_model="default_agent_model",
            field_name_thinking="default_agent_thinking_level",
        )

    def repository_rows(self) -> list[RepositoryRow]:
        """The list in the order it was built, each row with its subscribers' chips; a row is reachable while the
        account may run there, so its note and a job's not-found answer never disagree."""
        rows = list(
            ServiceAccountRepository.objects
            .listed_for(self.account)
            .prefetch_related("subscribers")
            .order_by("created_at", "pk")
        )
        reachable = runnable_repo_ids(self.account, [row.repo_id for row in rows])
        return [
            RepositoryRow(
                repo_id=row.repo_id, reachable=row.repo_id in reachable, subscribers=RepositorySubscribers(row).chips()
            )
            for row in rows
        ]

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
        servers = MCPServer.objects.user_servers(self.account).select_related("user")  # ty: ignore[missing-attribute]
        rows = ServerList(self.viewer)
        return [rows.row(server) for server in servers]
