"""A thread for one request's or one chat run's database work.

Django keeps a connection per thread, and the connection pool never gets one back when its thread ends still holding
it. A unit of work that gets a thread of its own runs inside ``DatabaseThread``, never a bare
``ThreadSensitiveContext``.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from django.db import connections

from asgiref.sync import ThreadSensitiveContext  # noqa: TID251

if TYPE_CHECKING:
    from types import TracebackType


class DatabaseThread(ThreadSensitiveContext):
    """Runs the block's thread-sensitive work, ORM calls included, on a thread of its own, whatever context the block
    inherited, and closes that thread's database connections after the last of it."""

    def __init__(self) -> None:
        self._thread = ThreadPoolExecutor(max_workers=1)
        super().__init__(executor=self._thread)

    async def __aexit__(
        self, exc: type[BaseException] | None, value: BaseException | None, tb: TracebackType | None
    ) -> None:
        await super().__aexit__(exc, value, tb)
        closed = asyncio.wrap_future(self._thread.submit(connections.close_all))
        self._thread.shutdown(wait=False)
        # Shielded: cancelling the wait would take the close off the thread's queue.
        await asyncio.shield(closed)
