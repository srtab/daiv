from __future__ import annotations

import asyncio
import logging
import re
from contextlib import nullcontext
from typing import TYPE_CHECKING

from django.core.cache import cache
from django.utils.translation import gettext_noop

import httpx
from pydantic import ValidationError

from core.site_settings import site_settings

from .client import DAIVSandboxClient
from .schemas import SandboxCapabilities, SandboxNodeStatus, SandboxVersion

if TYPE_CHECKING:
    from collections.abc import Awaitable

logger = logging.getLogger("daiv.sandbox")

CAPABILITIES_CACHE_KEY = "sandbox:capabilities"
CAPABILITIES_CACHE_TTL = 300
UNREACHABLE_CACHE_TTL = 60
UNREACHABLE = "unreachable"
VERSION_FLOOR = (1, 0)

NO_BROWSER_MESSAGE = gettext_noop("The sandbox service does not support the browser, so runs get no browser tools.")
BELOW_FLOOR_MESSAGE = gettext_noop(
    "DAIV requires daiv-sandbox 1.0 or later, and the sandbox service reports %(version)s. Runs still start, but "
    "upgrade the sandbox service."
)


class SandboxStatus(SandboxCapabilities, SandboxNodeStatus):
    """What the sandbox service can do, with the version it reports and the runtime and clock warning of the node that
    answered; a reading the service did not give is empty."""

    version: str = ""

    @property
    def below_floor(self) -> bool:
        """Whether the version reads as older than 1.0. A version that does not read as one, such as a commit build's
        ``sha-…`` or a local build's ``dev-…``, is not below it; a 1.0 pre-release counts as 1.0."""
        match = re.match(r"v?(\d+)\.(\d+)", self.version)
        return match is not None and (int(match[1]), int(match[2])) < VERSION_FLOOR

    @property
    def enforces_path_prefix(self) -> bool:
        """Whether an egress rule's ``path_prefix`` limits it. An older service may run a proxy that ignores the field
        and applies the rule to the whole host, so an unread version counts as one that does."""
        return bool(self.version) and not self.below_floor

    def warnings(self) -> list[str]:
        """The messages that apply under the current settings, untranslated; each is formatted with ``version``."""
        messages = []
        if self.below_floor:
            messages.append(BELOW_FLOOR_MESSAGE)
        if not self.browser and site_settings.sandbox_browser_enabled:
            messages.append(NO_BROWSER_MESSAGE)
        return messages


class SandboxCapabilityProbe:
    """What the sandbox service can do and reports, asked at most once per cache period across the workers sharing
    the cache.

    A missing browser while the site's Browser setting is on, and a version below 1.0, are logged at ERROR on each fresh
    answer, so an operator sees them once per period instead of once per run. No reading refuses or delays a run.
    """

    async def aget(self, client: DAIVSandboxClient | None = None) -> SandboxStatus | None:
        """The service's answer; ``None`` when it could not be asked, which is cached for a shorter period, so a
        service that is down delays one run start or page view per period rather than each. Never raises: a cache
        that fails, or holds a value that no longer parses, is passed over and the service is asked."""
        try:
            cached = await cache.aget(CAPABILITIES_CACHE_KEY)
        except Exception:
            logger.warning("Could not read the sandbox capabilities from the cache", exc_info=True)
            cached = None
        if cached == UNREACHABLE:
            return None
        if cached is not None:
            try:
                return SandboxStatus.model_validate(cached)
            except ValidationError:
                logger.warning("Ignored a cached sandbox capabilities value that does not parse", exc_info=True)
        status = await self._fetch(client)
        try:
            if status is None:
                await cache.aset(CAPABILITIES_CACHE_KEY, UNREACHABLE, UNREACHABLE_CACHE_TTL)
            else:
                await cache.aset(CAPABILITIES_CACHE_KEY, status.model_dump(), CAPABILITIES_CACHE_TTL)
        except Exception:
            logger.warning("Could not cache the sandbox capabilities", exc_info=True)
        return status

    async def _fetch(self, client: DAIVSandboxClient | None) -> SandboxStatus | None:
        """Capabilities first, since without them there is no answer; then the version and the node together, each
        left empty when it cannot be read."""
        try:
            async with DAIVSandboxClient() if client is None else nullcontext(client) as service:
                capabilities = await service.get_capabilities()
                version, node = await asyncio.gather(
                    self._aread_or(SandboxVersion(version=""), service.get_version(), "its version"),
                    self._aread_or(SandboxNodeStatus(), service.get_node_status(), "the status of its node"),
                )
        except httpx.HTTPError, ValueError:
            logger.exception(
                "Could not ask the sandbox service for its capabilities, so runs go without what depends on them."
            )
            return None
        status = SandboxStatus(**capabilities.model_dump(), **version.model_dump(), **node.model_dump())
        for message in status.warnings():
            logger.error(message, {"version": status.version})
        return status

    @staticmethod
    async def _aread_or[T](empty: T, reading: Awaitable[T], subject: str) -> T:
        try:
            return await reading
        except httpx.HTTPError, ValueError:
            logger.warning("Could not ask the sandbox service for %s", subject, exc_info=True)
            return empty
