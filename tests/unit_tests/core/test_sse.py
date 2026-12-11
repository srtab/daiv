import asyncio
from unittest.mock import patch

import pytest

from core.sse import OpenStreams, _request_connection_released, sse_response, stream_query


async def test_an_async_stream_hands_back_the_request_connection_before_its_first_frame():
    order = []

    async def frames():
        order.append("first frame")
        yield "data: 1\n\n"

    with patch("core.sse.close_old_connections", side_effect=lambda: order.append("released")):
        chunks = [chunk async for chunk in sse_response(frames())]

    assert order == ["released", "first frame"]
    assert chunks == [b"data: 1\n\n"]


async def test_closing_the_released_stream_closes_the_endpoint_generator():
    closed = []

    async def frames():
        try:
            yield "a"
            yield "b"
        finally:
            closed.append(True)

    with patch("core.sse.close_old_connections"):
        stream = _request_connection_released(frames())
        assert await anext(stream) == "a"
        await stream.aclose()

    assert closed == [True]


async def test_a_stream_query_returns_its_result_and_hands_the_connection_back():
    @stream_query
    def read(value):
        return value * 2

    with patch("core.sse.close_old_connections") as release:
        assert await read(21) == 42

    release.assert_called_once_with()


async def test_a_failing_stream_query_still_hands_the_connection_back():
    @stream_query
    def read():
        raise ValueError("connection lost")

    with patch("core.sse.close_old_connections") as release, pytest.raises(ValueError, match="connection lost"):
        await read()

    release.assert_called_once_with()


def _frames_then_wait(ended: list[bool]):
    async def frames():
        try:
            yield "a"
            await asyncio.Event().wait()
            yield "never"  # pragma: no cover
        finally:
            ended.append(True)

    return frames()


async def test_closing_open_streams_ends_a_stream_waiting_for_its_next_frame():
    streams, ended = OpenStreams(), []
    stream = streams.until_closed(_frames_then_wait(ended))
    assert await anext(stream) == "a"

    asyncio.get_running_loop().call_soon(streams.close_all)

    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert ended == [True]


async def test_a_stream_opened_after_the_close_ends_before_its_first_frame():
    streams, ended = OpenStreams(), []
    streams.close_all()

    assert [frame async for frame in streams.until_closed(_frames_then_wait(ended))] == []


async def test_a_timeout_the_stream_raises_itself_is_not_taken_for_a_close():
    async def frames():
        raise TimeoutError("relay read timed out")
        yield  # pragma: no cover

    with pytest.raises(TimeoutError, match="relay read timed out"):
        await anext(OpenStreams().until_closed(frames()))


async def test_an_sse_response_ends_when_the_process_closes_its_streams():
    streams, ended = OpenStreams(), []

    with patch("core.sse.close_old_connections"), patch("core.sse.open_streams", streams):
        body = aiter(sse_response(_frames_then_wait(ended)))
        assert await anext(body) == b"a"
        asyncio.get_running_loop().call_soon(streams.close_all)

        assert [chunk async for chunk in body] == []
    assert ended == [True]
