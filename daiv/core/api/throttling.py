from typing import TYPE_CHECKING

from ninja.throttling import AuthRateThrottle, UserRateThrottle

from core.site_settings import site_settings

if TYPE_CHECKING:
    from django.http import HttpRequest


class PerUserRateThrottle(AuthRateThrottle):
    """Buckets keyed on the user's primary key, not ninja's default ``str(request.auth)``, which for ``User`` is the
    display name: shared by users and editable by its owner."""

    def get_cache_key(self, request: HttpRequest) -> str:
        user = getattr(request, "auth", None)
        if user is None:
            return super().get_cache_key(request)
        return self.cache_format % {"scope": self.scope, "ident": user.pk}


class JobsRateThrottle(PerUserRateThrottle):
    """Per-user throttle for endpoints that kick off agent runs.

    Rate is read from ``site_settings.jobs_throttle_rate`` on each request, so
    the admin can change it without a redeploy, and never when the throttle is built: the API modules build theirs at
    import, and ``django-admin migrate`` imports the URLconf for its system checks before it applies the migration a
    new ``SiteConfiguration`` field needs. An explicit ``rate`` is used as given; ``rate`` always holds the rate in
    effect for the current request. Both the API job endpoint and the chat completion endpoint use this — both spin
    up sandbox/agent work on each call, so a single per-user budget is the right default.
    """

    THROTTLE_RATES: dict[str, str | None] = {}

    def __init__(self, rate: str | None = None) -> None:
        """Ninja's ``__init__`` resolves the rate here; ``allow_request`` resolves the site setting (see the class)."""
        self.rate = rate
        self._site_rate = rate is None
        self.num_requests, self.duration = self.parse_rate(rate)

    def get_rate(self) -> str | None:
        return site_settings.jobs_throttle_rate

    def allow_request(self, request: HttpRequest) -> bool:
        if self._site_rate:
            self.rate = self.get_rate()
            self.num_requests, self.duration = self.parse_rate(self.rate)
        return super().allow_request(request)


class SpendRateThrottle(PerUserRateThrottle):
    """Per-user throttle for reading spend records. A read starts no agent work, so the fixed rate only guards
    against runaway clients, in a bucket of its own."""

    scope = "spend"
    RATE = "60/m"

    def __init__(self, rate: str = RATE) -> None:
        super().__init__(rate)


class SpendExportThrottle(UserRateThrottle):
    """Per-user throttle for the Spend page's CSV export, which streams every record of its period, all time
    included."""

    scope = "spend_export"
    RATE = "10/h"

    def __init__(self, rate: str = RATE) -> None:
        super().__init__(rate)
