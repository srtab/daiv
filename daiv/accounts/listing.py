from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Literal

from django.db.models import Case, Count, Value, When
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext, pgettext

from accounts.managers import EXPIRES_SOON_DAYS

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.models import QuerySet

    from accounts.models import APIKey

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
    """The state of each of ``keys`` on the API keys page, in the rows and in the counts above them."""

    def __init__(self, keys: QuerySet[APIKey]):
        self.keys = keys
        self.now = timezone.now()

    def summary(self) -> dict[str, int]:
        """How many of the keys, on every page, are in each bucket ``state`` puts them in."""
        bucket = Case(
            When(revoked=True, then=Value("revoked")),
            When(expires_at__lte=self.now, then=Value("expired")),
            When(user__is_active=False, then=Value("owner_inactive")),
            When(expires_at__lte=self.now + timedelta(days=EXPIRES_SOON_DAYS), then=Value("expiring")),
            default=Value("active"),
        )
        counts = dict(self.keys.order_by().values_list(bucket).annotate(count=Count("pk")))
        return {"total": sum(counts.values()), **counts}

    def rows(self, page: Iterable[APIKey]) -> list[APIKeyRow]:
        return [APIKeyRow(key=key, state=self.state(key)) for key in page]

    def state(self, key: APIKey) -> KeyState:
        expiry = key.expiry_state(self.now)
        if expiry == "revoked":
            return KeyState("revoked", "pending", _("Revoked"))
        if expiry == "expired":
            return KeyState("expired", "failed", _("Expired"))
        if not key.user.is_active:
            return KeyState("owner_inactive", "pending", _("Owner inactive"))
        if expiry == "expiring":
            days_left = key.days_until_expiry(self.now) or 0
            label = ngettext("Expires in %(count)d day", "Expires in %(count)d days", days_left) % {"count": days_left}
            return KeyState("expiring", "waiting", label)
        return KeyState("active", "success", pgettext("API key", "Active"))
