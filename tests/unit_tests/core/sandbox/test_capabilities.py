import logging
from unittest.mock import ANY, AsyncMock, Mock

from django.core.cache import cache

import httpx
import pytest
from pydantic import ValidationError

from core.sandbox.capabilities import (
    BELOW_FLOOR_MESSAGE,
    CAPABILITIES_CACHE_KEY,
    NO_BROWSER_MESSAGE,
    UNREACHABLE_CACHE_TTL,
    SandboxCapabilityProbe,
    SandboxStatus,
)
from core.sandbox.schemas import SandboxCapabilities, SandboxNodeStatus, SandboxVersion

_REQUEST = httpx.Request("GET", "http://sandbox.test/")
_VERSION_1_0 = SandboxVersion(version="v1.0.0")
_RUNSC_NODE = SandboxNodeStatus(runtime="runsc")


def _client(
    result=None,
    error: Exception | None = None,
    *,
    version: SandboxVersion | None = _VERSION_1_0,
    version_error: Exception | None = None,
    node: SandboxNodeStatus | None = _RUNSC_NODE,
    node_error: Exception | None = None,
):
    client = Mock()
    client.get_capabilities = AsyncMock(return_value=result, side_effect=error)
    client.get_version = AsyncMock(return_value=version, side_effect=version_error)
    client.get_node_status = AsyncMock(return_value=node, side_effect=node_error)
    return client


def _status_error(status: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(str(status), request=_REQUEST, response=httpx.Response(status, request=_REQUEST))


def _levels(caplog) -> list[int]:
    return [r.levelno for r in caplog.records if r.name == "daiv.sandbox"]


async def test_aget_caches_the_answer_across_calls():
    client = _client(
        SandboxCapabilities(browser=True), node=SandboxNodeStatus(runtime="runsc", clock_warning="clocksource is hpet")
    )

    first = await SandboxCapabilityProbe().aget(client)
    second = await SandboxCapabilityProbe().aget(client)

    expected = SandboxStatus(browser=True, version="v1.0.0", runtime="runsc", clock_warning="clocksource is hpet")
    assert first == expected
    assert second == expected
    client.get_capabilities.assert_awaited_once()
    client.get_version.assert_awaited_once()
    client.get_node_status.assert_awaited_once()


async def test_aget_reports_no_browser_on_an_old_service_and_logs_once_per_refresh(caplog, monkeypatch):
    monkeypatch.setenv("DAIV_SANDBOX_BROWSER_ENABLED", "true")
    client = _client(SandboxCapabilities(browser=False))

    with caplog.at_level(logging.ERROR, logger="daiv.sandbox"):
        assert (await SandboxCapabilityProbe().aget(client)).browser is False
        assert (await SandboxCapabilityProbe().aget(client)).browser is False

    assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == [NO_BROWSER_MESSAGE]


async def test_aget_does_not_log_no_browser_while_the_browser_setting_is_off(caplog, monkeypatch):
    monkeypatch.setenv("DAIV_SANDBOX_BROWSER_ENABLED", "false")
    client = _client(SandboxCapabilities(browser=False))

    with caplog.at_level(logging.WARNING, logger="daiv.sandbox"):
        assert (await SandboxCapabilityProbe().aget(client)).browser is False

    assert _levels(caplog) == []


async def test_aget_answers_none_on_a_transport_error_and_keeps_that_answer_for_a_shorter_period(caplog, monkeypatch):
    aset = AsyncMock(wraps=cache.aset)
    monkeypatch.setattr("core.sandbox.capabilities.cache.aset", aset)
    client = _client(error=httpx.ConnectError("refused"))

    with caplog.at_level(logging.ERROR, logger="daiv.sandbox"):
        assert await SandboxCapabilityProbe().aget(client) is None
        client.get_capabilities.side_effect = None
        client.get_capabilities.return_value = SandboxCapabilities(browser=True)
        assert await SandboxCapabilityProbe().aget(client) is None

    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1
    client.get_capabilities.assert_awaited_once()
    client.get_version.assert_not_awaited()
    client.get_node_status.assert_not_awaited()
    aset.assert_awaited_once_with(CAPABILITIES_CACHE_KEY, ANY, UNREACHABLE_CACHE_TTL)


async def test_aget_asks_again_when_the_cached_value_does_not_parse():
    await cache.aset(CAPABILITIES_CACHE_KEY, {"browser": "maybe"})
    client = _client(SandboxCapabilities(browser=True))

    assert (await SandboxCapabilityProbe().aget(client)).browser is True
    client.get_capabilities.assert_awaited_once()


async def test_aget_reads_an_answer_cached_before_the_version_and_node_were_asked_with_empty_readings():
    await cache.aset(CAPABILITIES_CACHE_KEY, {"browser": True})
    client = _client(SandboxCapabilities(browser=False))

    assert await SandboxCapabilityProbe().aget(client) == SandboxStatus(browser=True)
    client.get_capabilities.assert_not_awaited()


async def test_aget_asks_the_service_when_the_cache_fails(monkeypatch):
    monkeypatch.setattr("core.sandbox.capabilities.cache.aget", AsyncMock(side_effect=ConnectionError("redis down")))
    monkeypatch.setattr("core.sandbox.capabilities.cache.aset", AsyncMock(side_effect=ConnectionError("redis down")))
    client = _client(SandboxCapabilities(browser=True))

    assert (await SandboxCapabilityProbe().aget(client)).browser is True
    client.get_capabilities.assert_awaited_once()


async def test_aget_opens_its_own_client_when_none_is_given(monkeypatch):
    opened = _client(SandboxCapabilities(browser=True))

    class FakeClient:
        async def __aenter__(self):
            return opened

        async def __aexit__(self, *exc):
            return None

    monkeypatch.setattr("core.sandbox.capabilities.DAIVSandboxClient", FakeClient)

    assert (await SandboxCapabilityProbe().aget()).browser is True
    opened.get_capabilities.assert_awaited_once()


@pytest.mark.parametrize(
    "error", [ValueError("Expecting value"), ValidationError.from_exception_data("SandboxCapabilities", [])]
)
async def test_aget_answers_none_on_a_malformed_answer(error):
    assert await SandboxCapabilityProbe().aget(_client(error=error)) is None


async def test_aget_logs_a_version_below_1_0_once_per_refresh_and_keeps_the_browser(caplog):
    client = _client(SandboxCapabilities(browser=True), version=SandboxVersion(version="v0.6.1"))

    with caplog.at_level(logging.WARNING, logger="daiv.sandbox"):
        first = await SandboxCapabilityProbe().aget(client)
        second = await SandboxCapabilityProbe().aget(client)

    assert first == second
    assert first.browser is True
    assert first.below_floor is True
    assert [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "daiv.sandbox"] == [
        (logging.ERROR, BELOW_FLOOR_MESSAGE % {"version": "v0.6.1"})
    ]


@pytest.mark.parametrize("version", ["sha-badc0cc", "dev-abc", "1.0.0", "v1.0.0", "v1.0.0-rc.1"])
async def test_aget_logs_nothing_for_a_version_of_1_0_or_one_that_does_not_read_as_a_version(caplog, version):
    client = _client(SandboxCapabilities(browser=True), version=SandboxVersion(version=version))

    with caplog.at_level(logging.DEBUG, logger="daiv.sandbox"):
        status = await SandboxCapabilityProbe().aget(client)

    assert status.version == version
    assert status.below_floor is False
    assert _levels(caplog) == []


@pytest.mark.parametrize(
    "version_error",
    [_status_error(500), httpx.ConnectError("refused"), ValueError("Expecting value")],
    ids=["500", "connection-error", "unparsable"],
)
async def test_aget_keeps_the_browser_answer_when_the_version_cannot_be_read(caplog, version_error):
    client = _client(SandboxCapabilities(browser=True), version_error=version_error)

    with caplog.at_level(logging.WARNING, logger="daiv.sandbox"):
        status = await SandboxCapabilityProbe().aget(client)

    assert status == SandboxStatus(browser=True, runtime="runsc")
    assert _levels(caplog) == [logging.WARNING]


async def test_aget_answers_with_the_runtime_and_clock_warning_of_a_degraded_node(caplog):
    node = SandboxNodeStatus(runtime="runc", clock_warning="clocksource is hpet")
    client = _client(SandboxCapabilities(browser=True), node=node)

    with caplog.at_level(logging.WARNING, logger="daiv.sandbox"):
        status = await SandboxCapabilityProbe().aget(client)

    assert (status.runtime, status.clock_warning) == ("runc", "clocksource is hpet")
    assert _levels(caplog) == []


@pytest.mark.parametrize(
    ("node_error", "warns"),
    [
        (None, False),
        (_status_error(503), True),
        (httpx.ConnectError("refused"), True),
        (ValidationError.from_exception_data("SandboxNodeStatus", []), True),
    ],
    ids=["404", "503", "connection-error", "unparsable"],
)
async def test_aget_answers_without_a_runtime_or_clock_warning_when_the_node_does_not(caplog, node_error, warns):
    client = _client(SandboxCapabilities(browser=True), node=None, node_error=node_error)

    with caplog.at_level(logging.WARNING, logger="daiv.sandbox"):
        status = await SandboxCapabilityProbe().aget(client)

    assert status == SandboxStatus(browser=True, version="v1.0.0")
    assert _levels(caplog) == ([logging.WARNING] if warns else [])


async def test_aget_answers_when_neither_the_version_nor_the_node_can_be_read():
    client = _client(
        SandboxCapabilities(browser=True), version_error=_status_error(500), node_error=httpx.ConnectError("refused")
    )

    assert await SandboxCapabilityProbe().aget(client) == SandboxStatus(browser=True)


@pytest.mark.parametrize(
    ("version", "below"),
    [
        ("0.6.1", True),
        ("v0.6.1", True),
        ("v0.9.12", True),
        ("1.0.0", False),
        ("v1.0.0", False),
        ("v1.0.0-rc.1", False),
        ("v1.2.0", False),
        ("2.0.0", False),
        ("sha-badc0cc", False),
        ("dev-abc", False),
        ("", False),
    ],
)
def test_below_floor_reads_the_major_and_minor_version(version, below):
    assert SandboxStatus(version=version).below_floor is below
