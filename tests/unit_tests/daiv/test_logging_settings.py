import io
import logging

import httpx
import pytest

from daiv.settings.components.logs import LOGGING


@pytest.fixture
def httpx_log():
    """What httpx writes under the project's own level for it."""
    logger = logging.getLogger("httpx")
    level, disabled = logger.level, logger.disabled
    handler = logging.StreamHandler(io.StringIO())
    logger.disabled = False
    logger.setLevel(LOGGING["loggers"]["httpx"]["level"])
    logger.addHandler(handler)
    yield handler.stream
    logger.removeHandler(handler)
    logger.setLevel(level)
    logger.disabled = disabled


def test_the_mcp_librarys_errors_stay_out_of_the_log():
    """They carry tracebacks with whole URLs, and Sentry makes an event of each ERROR record."""
    logger = logging.getLogger("mcp.client")
    level = logger.level
    logger.setLevel(LOGGING["loggers"]["mcp.client"]["level"])
    try:
        assert not logging.getLogger("mcp.client.sse").isEnabledFor(logging.ERROR)
    finally:
        logger.setLevel(level)


def test_a_requests_signed_url_stays_out_of_the_log(httpx_log):
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200))) as client:
        client.get("https://files.example.com/p.tar.gz?sig=s3cret")
    assert httpx_log.getvalue() == ""
