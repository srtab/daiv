from __future__ import annotations

import asyncio
import logging
import re
from contextlib import AsyncExitStack

from django.core.cache import cache
from django.utils.translation import gettext_noop

import httpx
from pydantic import ValidationError

from core.site_settings import site_settings

from .client import DAIVSandboxClient
from .schemas import SandboxCapabilities, SandboxNodeStatus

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


class SandboxStatus(SandboxCapabilities):
    """What the sandbox service can do, with the version it reports and the runtime and clock warning of the node that
    answered; a reading the service did not give is empty."""

    version: str = ""
    runtime: str = ""
    clock_warning: str = ""

    @property
    def below_floor(self) -> bool:
        """Whether the version reads as older than 1.0. A version that does not read as one, such as a commit build's
        ``sha-…`` or a local build's ``dev-…``, is not below it; a 1.0 pre-release counts as 1.0."""
        match = re.match(r"v?(\d+)\.(\d+)", self.version)
        return match is not None and (int(match[1]), int(match[2])) < VERSION_FLOOR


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
        async with AsyncExitStack() as stack:
            try:
                if client is None:
                    client = await stack.enter_async_context(DAIVSandboxClient())
                capabilities = await client.get_capabilities()
            except httpx.HTTPError, ValueError:
                logger.exception(
                    "Could not ask the sandbox service for its capabilities, so runs get no browser tools."
                )
                return None
            version, node = await asyncio.gather(self._aversion(client), self._anode_status(client))
        status = SandboxStatus(
            **capabilities.model_dump(), version=version, runtime=node.runtime, clock_warning=node.clock_warning
        )
        if not status.browser and site_settings.sandbox_browser_enabled:
            logger.error(NO_BROWSER_MESSAGE)
        if status.below_floor:
            logger.error(BELOW_FLOOR_MESSAGE, {"version": status.version})
        return status

    @staticmethod
    async def _aversion(client: DAIVSandboxClient) -> str:
        try:
            answer = await client.get_version()
        except httpx.HTTPError, ValueError:
            logger.warning("Could not ask the sandbox service for its version", exc_info=True)
            return ""
        return "" if answer is None else answer.version

    @staticmethod
    async def _anode_status(client: DAIVSandboxClient) -> SandboxNodeStatus:
        try:
            answer = await client.get_node_status()
        except httpx.HTTPError, ValueError:
            logger.warning("Could not ask the sandbox service for the status of its node", exc_info=True)
            return SandboxNodeStatus()
        return answer or SandboxNodeStatus()
