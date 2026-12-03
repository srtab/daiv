from unittest.mock import patch

import pytest

from core.sse import _request_connection_released, sse_response, stream_query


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
