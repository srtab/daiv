"""Shared server-sent-events plumbing.

Three endpoints stream SSE to the browser — the chat run tail
(``chat.api.views``), the session status stream (``sessions.views``) and the nav
badges (``dashboard.api.views``). They differ in what they put on the wire, not in
how it is framed, so the response wrapper, the frame syntax, the duration cap and
closing every stream when the process shuts down live here rather than being
restated per endpoint.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import aclosing
from functools import wraps
from typing import TYPE_CHECKING, Any

from django.db import close_old_connections  # noqa: TID251
from django.http import StreamingHttpResponse

from asgiref.sync import sync_to_async

if TYPE_CHECKING:
    from collections.abc import AsyncIterable, AsyncIterator, Callable, Coroutine, Iterable

# Bounds how long one connection occupies a worker. What the cap means to the client is
# each endpoint's own business: chat and nav close silently so EventSource reconnects
# (their resync), while ``sessions.views`` sends a final ``{"done": …, "complete": false}``
# that its JS re-subscribes on with a bounded budget.
STREAM_MAX_DURATION_S = 300.0

KEEP_ALIVE_FRAME = ": keep-alive\n\n"


def retry_frame(milliseconds: int) -> str:
    """Tell the browser how long to wait before reconnecting."""
    return f"retry: {milliseconds}\n\n"


def data_frame(data: Any, *, event: str | None = None, event_id: str | None = None) -> str:
    """One SSE frame, owning the field syntax and the blank-line terminator.

    ``data`` is JSON-encoded unless it is already a string — the chat tail forwards
    payloads Redis handed it, which are encoded upstream.
    """
    head = f"id: {event_id}\n" if event_id is not None else ""
    if event is not None:
        head += f"event: {event}\n"
    return f"{head}data: {data if isinstance(data, str) else json.dumps(data)}\n\n"


def end_frame(reason: str) -> str:
    """Terminal frame. Tells the client to stop reconnecting, unlike a silent close."""
    return data_frame({"reason": reason}, event="end")


def sse_response(frames: Iterable[str] | AsyncIterable[str]) -> StreamingHttpResponse:
    """Wrap a frame generator in the response every SSE endpoint shares.

    ``X-Accel-Buffering: no`` + ``Cache-Control: no-cache`` are the load-bearing
    headers that stop nginx from buffering the stream — keep them in one place so
    the callers can't drift.

    An async stream first hands back the DB connection its request thread opened (authentication, the view's own
    reads): Django returns it to the pool only when the response closes, minutes later for a stream. Reads the stream
    makes afterwards go through :func:`stream_query`.
    """
    if isinstance(frames, AsyncGenerator):
        frames = _request_connection_released(frames)
    return StreamingHttpResponse(
        frames, content_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


class OpenStreams:
    """The SSE streams open in this process, so its shutdown can end them all at once.

    The server holds its exit until every response has finished, and a stream otherwise runs to its duration cap,
    past the container's stop grace period. A stream ended this way closes silently, as at the cap, and the browser
    reconnects to the next process.
    """

    def __init__(self) -> None:
        self._waits: set[asyncio.Timeout] = set()
        self._closing = False

    async def until_closed(self, frames: AsyncIterator[str]) -> AsyncGenerator[str]:
        """Yield ``frames`` until :meth:`close_all`, which interrupts the wait for the next one."""
        while not self._closing:
            wait = asyncio.timeout(None)
            self._waits.add(wait)
            try:
                async with wait:
                    frame = await anext(frames, None)
            except TimeoutError:
                if wait.expired():
                    return
                raise
            finally:
                self._waits.discard(wait)
            if frame is None:
                return
            yield frame

    def close_all(self) -> None:
        """End every open stream, and any opened from now on before its first frame. Call it on the event loop."""
        if self._closing:
            return
        self._closing = True
        now = asyncio.get_running_loop().time()
        for wait in self._waits:
            wait.reschedule(now)


open_streams = OpenStreams()


async def _request_connection_released(frames: AsyncGenerator[str]) -> AsyncGenerator[str]:
    await sync_to_async(close_old_connections)()
    async with aclosing(frames), aclosing(open_streams.until_closed(frames)) as relayed:
        async for frame in relayed:
            yield frame


def stream_query[**P, R](func: Callable[P, R]) -> Callable[P, Coroutine[Any, Any, R]]:
    """Make ``func`` a DB read a stream can repeat for its whole life without holding a pooled connection.

    It runs off the request's thread, which would otherwise keep the connection until the response closes, and hands
    the connection back to the pool when it returns.
    """

    @wraps(func)
    def read(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return func(*args, **kwargs)
        finally:
            close_old_connections()

    return sync_to_async(read, thread_sensitive=False)
