"""The line that model calls wait in when their provider limits how many run at once.

Workers and app processes share the line through Redis, as two sorted sets per provider: its calls by arrival, and the
same calls by when their lease runs out. The oldest ``limit`` calls hold the slots. A call renews its lease while it
waits and while it runs, so the place of a call whose process was killed frees itself within ``LEASE_S``.

A call waits for as long as it takes, unless it comes from a short task that others queue behind: that one goes ahead
over the limit after ``SHORT_WAIT_S``, or at once when its worker shuts down. It keeps its place in the line meanwhile,
so it counts toward the limit as soon as the calls before it end.

A Redis failure costs the limit, never the call: the call goes ahead without a slot.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from redis.asyncio.retry import Retry as AsyncRetry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from core import worker_shutdown
from core.redis import SOCKET_TIMEOUT_S, redis_connections

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator

    import redis
    import redis.asyncio as aioredis

    from core.redis import RedisConnections

logger = logging.getLogger("daiv.automation")

LEASE_S = 30
RENEW_INTERVAL_S = 10
POLL_INTERVAL_S = 0.5
SHORT_WAIT_S = 10
# redis-py's default backs off over several retries, which every model call would sit through while Redis is down.
REDIS_RETRIES = 1

# A call's own lapsed lease is left alone, so a process that stalled keeps its place unless another call took it.
_RENEW_SCRIPT = """
local line, leases, call = KEYS[1], KEYS[2], ARGV[1]
local limit, lease = tonumber(ARGV[2]), tonumber(ARGV[3])
local time = redis.call('TIME')
local now = time[1] + time[2] / 1000000
for _, lapsed in ipairs(redis.call('ZRANGEBYSCORE', leases, '-inf', now)) do
  if lapsed ~= call then
    redis.call('ZREM', line, lapsed)
    redis.call('ZREM', leases, lapsed)
  end
end
redis.call('ZADD', line, 'NX', now, call)
redis.call('ZADD', leases, now + lease, call)
redis.call('EXPIRE', line, lease)
redis.call('EXPIRE', leases, lease)
return redis.call('ZRANK', line, call) < limit and 1 or 0
"""


class ModelCallSlot:
    """One model call's place in its provider's line. Built per call, and held once."""

    def __init__(
        self, provider_slug: str, limit: int, *, short_wait: bool = False, connections: RedisConnections | None = None
    ) -> None:
        self._provider_slug = provider_slug
        self._limit = limit
        self._short_wait = short_wait
        self._connections = connections or redis_connections
        self._call_id = uuid4().hex
        self._line_key = f"daiv:model-calls:{provider_slug}:line"
        self._leases_key = f"daiv:model-calls:{provider_slug}:leases"

    @contextlib.asynccontextmanager
    async def aheld(self) -> AsyncGenerator[None]:
        """Wait for a slot, and hold it until the block ends."""
        if not self._connections.configured:
            self._log_unlimited("DJANGO_REDIS_URL is not configured")
            yield
            return

        client = self._connections.build_async_client(socket_timeout=SOCKET_TIMEOUT_S)
        client.set_retry(AsyncRetry(NoBackoff(), REDIS_RETRIES))
        renewals: asyncio.Task | None = None
        in_line = True
        try:
            started = time.monotonic()
            try:
                while not (has_slot := await self._renew(client)) and not self._waited_out(started):
                    await asyncio.sleep(POLL_INTERVAL_S)
            except (RedisError, OSError) as err:
                in_line = False
                self._log_unlimited(err)
            else:
                self._log_wait(started, has_slot=bool(has_slot))
                renewals = asyncio.create_task(self._akeep_renewing(client))
            yield
        finally:
            if renewals is not None:
                renewals.cancel()
                await asyncio.wait({renewals})
            try:
                if in_line:
                    await client.zrem(self._line_key, self._call_id)
                await client.aclose()
            except (RedisError, OSError) as err:
                self._log_not_released(err)

    @contextlib.contextmanager
    def held(self) -> Generator[None]:
        """:meth:`aheld` for a caller with no event loop."""
        if not self._connections.configured:
            self._log_unlimited("DJANGO_REDIS_URL is not configured")
            yield
            return

        client = self._connections.build_sync_client()
        client.set_retry(Retry(NoBackoff(), REDIS_RETRIES))
        released = threading.Event()
        renewals: threading.Thread | None = None
        in_line = True
        try:
            started = time.monotonic()
            try:
                while not (has_slot := self._renew(client)) and not self._waited_out(started):
                    time.sleep(POLL_INTERVAL_S)
            except (RedisError, OSError) as err:
                in_line = False
                self._log_unlimited(err)
            else:
                self._log_wait(started, has_slot=bool(has_slot))
                renewals = threading.Thread(target=self._keep_renewing, args=(client, released), daemon=True)
                renewals.start()
            yield
        finally:
            released.set()
            if renewals is not None:
                renewals.join()
            try:
                if in_line:
                    client.zrem(self._line_key, self._call_id)
                client.close()
            except (RedisError, OSError) as err:
                self._log_not_released(err)

    def _renew(self, client: redis.Redis | aioredis.Redis) -> Any:
        """Join the line or stay in it; whether the call is among those that may run. Awaitable on an async client."""
        return client.eval(
            _RENEW_SCRIPT, 2, self._line_key, self._leases_key, self._call_id, str(self._limit), str(LEASE_S)
        )

    def _waited_out(self, started: float) -> bool:
        return self._short_wait and (time.monotonic() - started >= SHORT_WAIT_S or worker_shutdown.requested())

    async def _akeep_renewing(self, client: aioredis.Redis) -> None:
        while True:
            await asyncio.sleep(RENEW_INTERVAL_S)
            try:
                await self._renew(client)
            except (RedisError, OSError) as err:
                self._log_not_renewed(err)

    def _keep_renewing(self, client: redis.Redis, released: threading.Event) -> None:
        while not released.wait(RENEW_INTERVAL_S):
            try:
                self._renew(client)
            except (RedisError, OSError) as err:
                self._log_not_renewed(err)

    def _log_wait(self, started: float, *, has_slot: bool) -> None:
        waited = time.monotonic() - started
        if not has_slot:
            logger.info("A model call to provider %r went over the limit after %.1fs", self._provider_slug, waited)
        elif waited >= POLL_INTERVAL_S:
            logger.info("A model call to provider %r waited %.1fs for a slot", self._provider_slug, waited)

    def _log_unlimited(self, reason: object) -> None:
        logger.warning("Provider %r: calling the model without a slot: %s", self._provider_slug, reason)

    def _log_not_renewed(self, err: Exception) -> None:
        logger.warning("Provider %r: could not renew a model call's slot: %s", self._provider_slug, err)

    def _log_not_released(self, err: Exception) -> None:
        logger.warning(
            "Provider %r: could not release a model call's slot, which expires in %ss: %s",
            self._provider_slug,
            LEASE_S,
            err,
        )
