"""An in-memory stand-in for the Redis line of ``automation.agent.model_call_slots``.

It keeps the order and the limit but no leases: only a real Redis can tell whether the script's expiry works.
"""

from __future__ import annotations

from redis.exceptions import ConnectionError as RedisConnectionError


class FakeCallLine:
    """Takes the place of ``redis_connections``; ``calls`` is the line, oldest first."""

    configured = True

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.down = False

    def build_async_client(self, *, socket_timeout: float | None = None) -> _AsyncClient:
        return _AsyncClient(self)

    def renew(self, call_id: str, limit: str) -> int:
        self._check()
        if call_id not in self.calls:
            self.calls.append(call_id)
        return int(self.calls.index(call_id) < int(limit))

    def remove(self, call_id: str) -> None:
        self._check()
        self.calls.remove(call_id)

    def _check(self) -> None:
        if self.down:
            raise RedisConnectionError("refused")


class _AsyncClient:
    def __init__(self, line: FakeCallLine) -> None:
        self._line = line

    def set_retry(self, retry) -> None: ...

    async def eval(self, script, numkeys, line_key, leases_key, call_id, limit, lease):
        return self._line.renew(call_id, limit)

    async def zrem(self, key, call_id):
        self._line.remove(call_id)

    async def aclose(self) -> None: ...
