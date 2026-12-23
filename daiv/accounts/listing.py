from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext, pgettext

from accounts.managers import EXPIRES_SOON_DAYS
from accounts.models import APIKey

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from django.db.models import QuerySet

    from accounts.models import User

KeyBucket = Literal["active", "expiring", "owner_inactive", "expired", "revoked"]


@dataclass(frozen=True)
class KeyState:
    bucket: KeyBucket
    tone: str
    label: str


@dataclass(frozen=True)
class APIKeyRow:
    key: APIKey
    state: KeyState

    @property
    def muted(self) -> bool:
        return self.state.bucket in ("owner_inactive", "expired", "revoked")


class APIKeyList:
    """The API keys page as ``viewer`` sees it: their own keys, or everyone's when an admin asks for ``SCOPE_ALL``."""

    SCOPE_MINE = "mine"
    SCOPE_ALL = "all"

    def __init__(self, viewer: User, *, scope: str = "", now: datetime | None = None):
        self.viewer = viewer
        self.scope = self.SCOPE_ALL if viewer.is_admin and scope == self.SCOPE_ALL else self.SCOPE_MINE
        self.now = now or timezone.now()

    def keys(self) -> QuerySet[APIKey]:
        keys = APIKey.objects.select_related("user").order_by("revoked", "-created")
        return keys if self.scope == self.SCOPE_ALL else keys.filter(user=self.viewer)

    def scope_counts(self) -> dict[str, int]:
        return {
            self.SCOPE_MINE: APIKey.objects.filter(user=self.viewer).count(),
            self.SCOPE_ALL: APIKey.objects.count(),
        }

    def summary(self) -> dict[str, int]:
        """How many of the listed keys, on every page, are in each state."""
        keys = self.keys().only("revoked", "expires_at", "user__is_active")
        counts = Counter(self.state(key).bucket for key in keys)
        return {"total": counts.total(), **counts}

    def rows(self, keys: Iterable[APIKey]) -> list[APIKeyRow]:
        return [APIKeyRow(key=key, state=self.state(key)) for key in keys]

    def state(self, key: APIKey) -> KeyState:
        days_left = key.days_until_expiry(self.now)
        if key.revoked:
            return KeyState("revoked", "pending", _("Revoked"))
        if days_left == 0:
            return KeyState("expired", "failed", _("Expired"))
        if not key.user.is_active:
            return KeyState("owner_inactive", "pending", _("Owner inactive"))
        if days_left is not None and days_left <= EXPIRES_SOON_DAYS:
            label = ngettext("Expires in %(count)d day", "Expires in %(count)d days", days_left) % {"count": days_left}
            return KeyState("expiring", "waiting", label)
        return KeyState("active", "success", pgettext("API key", "Active"))
