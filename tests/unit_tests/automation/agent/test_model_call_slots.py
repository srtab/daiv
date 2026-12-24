"""The line of model calls. Its order, limit and leases live in a Lua script, so those tests need a real Redis and
skip without ``DAIV_TEST_REDIS_URL``, which CI sets."""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from unittest.mock import Mock

import pytest

from automation.agent import model_call_slots
from automation.agent.model_call_slots import ModelCallSlot
from core.redis import RedisConnections
from tests.unit_tests.automation.agent.model_call_line import FakeCallLine

REDIS_URL = os.environ.get("DAIV_TEST_REDIS_URL", "")


@pytest.fixture(autouse=True)
def _fast_polling(monkeypatch):
    monkeypatch.setattr(model_call_slots, "POLL_INTERVAL_S", 0.01)


async def _until(condition) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


class _Call:
    """A model call that runs from when it gets its slot until :meth:`finish`."""

    def __init__(self, slot: ModelCallSlot) -> None:
        self.running = False
        self._finished = asyncio.Event()
        self.task = asyncio.create_task(self._run(slot))

    async def _run(self, slot: ModelCallSlot) -> None:
        async with slot.aheld():
            self.running = True
            try:
                await self._finished.wait()
            finally:
                self.running = False

    async def finish(self) -> None:
        self._finished.set()
        await self.task

    async def cancel(self) -> None:
        self.task.cancel()
        await asyncio.wait({self.task})


class TestRelease:
    @pytest.fixture
    def line(self) -> FakeCallLine:
        return FakeCallLine()

    async def test_a_waiting_call_starts_when_the_slot_is_released(self, line):
        first = _Call(ModelCallSlot("vllm", 1, connections=line))
        await _until(lambda: first.running)
        second = _Call(ModelCallSlot("vllm", 1, connections=line))
        await _until(lambda: len(line.calls) == 2)
        assert not second.running

        await first.finish()

        await _until(lambda: second.running)
        await second.finish()
        assert line.calls == []

    async def test_a_failed_call_releases_its_slot(self, line):
        with pytest.raises(ValueError, match="model error"):
            async with ModelCallSlot("vllm", 1, connections=line).aheld():
                raise ValueError("model error")
        assert line.calls == []

    def test_a_failed_sync_call_releases_its_slot(self, line):
        with pytest.raises(ValueError, match="model error"), ModelCallSlot("vllm", 1, connections=line).held():
            assert len(line.calls) == 1
            raise ValueError("model error")
        assert line.calls == []

    async def test_a_cancelled_call_leaves_the_line_while_running_and_while_waiting(self, line):
        running = _Call(ModelCallSlot("vllm", 1, connections=line))
        await _until(lambda: running.running)
        waiting = _Call(ModelCallSlot("vllm", 1, connections=line))
        await _until(lambda: len(line.calls) == 2)

        await waiting.cancel()
        assert waiting.task.cancelled()
        assert len(line.calls) == 1

        await running.cancel()
        assert running.task.cancelled()
        assert line.calls == []


class TestShortWait:
    @pytest.fixture
    def line(self) -> FakeCallLine:
        line = FakeCallLine()
        line.calls = ["earlier"]
        return line

    @pytest.fixture(params=["waited out", "worker shutting down"])
    def _over(self, request, monkeypatch) -> None:
        if request.param == "waited out":
            monkeypatch.setattr(model_call_slots, "SHORT_WAIT_S", 0.05)
        else:
            monkeypatch.setattr(model_call_slots.worker_shutdown, "requested", lambda: True)

    @pytest.mark.usefixtures("_over")
    async def test_it_goes_ahead_over_the_limit_and_keeps_its_place(self, line):
        async with asyncio.timeout(5):
            async with ModelCallSlot("vllm", 1, short_wait=True, connections=line).aheld():
                assert len(line.calls) == 2
        assert line.calls == ["earlier"]

    @pytest.mark.usefixtures("_over")
    async def test_a_sync_one_does_too(self, line):
        def call() -> int:
            with ModelCallSlot("vllm", 1, short_wait=True, connections=line).held():
                return len(line.calls)

        async with asyncio.timeout(5):
            assert await asyncio.to_thread(call) == 2
        assert line.calls == ["earlier"]

    async def test_it_waits_for_a_slot_first(self, line):
        call = _Call(ModelCallSlot("vllm", 1, short_wait=True, connections=line))
        await _until(lambda: len(line.calls) == 2)
        await asyncio.sleep(0.05)
        assert not call.running

        line.calls.remove("earlier")
        await _until(lambda: call.running)
        await call.finish()

    @pytest.mark.usefixtures("_over")
    async def test_other_calls_keep_waiting(self, line):
        call = _Call(ModelCallSlot("vllm", 1, connections=line))
        await asyncio.sleep(0.2)
        assert not call.running
        await call.cancel()


class TestRedisFailure:
    @pytest.fixture(params=["down", "unconfigured"])
    def line(self, request) -> FakeCallLine:
        line = FakeCallLine()
        line.down = request.param == "down"
        line.configured = request.param != "unconfigured"
        return line

    @pytest.fixture
    def warning(self, monkeypatch) -> Mock:
        warning = Mock()
        monkeypatch.setattr(model_call_slots.logger, "warning", warning)
        return warning

    async def test_the_call_goes_ahead_without_a_slot(self, line, warning):
        async with ModelCallSlot("vllm", 1, connections=line).aheld():
            pass
        warning.assert_called_once()

    def test_the_sync_call_goes_ahead_without_a_slot(self, line, warning):
        with ModelCallSlot("vllm", 1, connections=line).held():
            pass
        warning.assert_called_once()

    async def test_a_failed_release_does_not_fail_the_call(self, warning):
        line = FakeCallLine()
        async with ModelCallSlot("vllm", 1, connections=line).aheld():
            line.down = True
        warning.assert_called_once()

    def test_a_failed_sync_release_does_not_fail_the_call(self, warning):
        line = FakeCallLine()
        with ModelCallSlot("vllm", 1, connections=line).held():
            line.down = True
        warning.assert_called_once()

    async def test_a_failed_renewal_does_not_end_the_renewals(self, warning, monkeypatch):
        monkeypatch.setattr(model_call_slots, "RENEW_INTERVAL_S", 0.01)
        line = FakeCallLine()
        async with ModelCallSlot("vllm", 1, connections=line).aheld():
            line.down = True
            await _until(lambda: warning.called)
            line.down = False
            line.calls.clear()
            await _until(lambda: line.calls)


@pytest.mark.skipif(not REDIS_URL, reason="needs a Redis in DAIV_TEST_REDIS_URL")
class TestLineOnRedis:
    @pytest.fixture(autouse=True)
    def _redis(self, settings):
        settings.DJANGO_REDIS_URL = REDIS_URL

    @pytest.fixture
    def slug(self) -> str:
        return f"test-{uuid.uuid4().hex}"

    @asynccontextmanager
    async def _joined(self, slot: ModelCallSlot):
        """A client whose ``slot`` joined the line once and renews nothing, as one whose process was killed."""
        client = RedisConnections().build_async_client(socket_timeout=5)
        await slot._renew(client)
        try:
            yield client
        finally:
            await client.aclose()

    async def test_slots_go_to_the_oldest_calls(self, slug):
        calls = []
        for position in range(4):
            calls.append(_Call(ModelCallSlot(slug, 2)))
            if position < 2:
                await _until(lambda: calls[-1].running)
            else:
                await asyncio.sleep(0.05)
        assert [call.running for call in calls] == [True, True, False, False]

        await calls[1].finish()
        await _until(lambda: calls[2].running)
        assert [call.running for call in calls] == [True, False, True, False]

        for call in calls:
            await call.finish()

    async def test_a_lowered_limit_holds_back_the_next_calls_only(self, slug):
        first, second = _Call(ModelCallSlot(slug, 2)), _Call(ModelCallSlot(slug, 2))
        await _until(lambda: first.running and second.running)
        third = _Call(ModelCallSlot(slug, 1))
        await first.finish()
        await asyncio.sleep(0.05)
        assert second.running
        assert not third.running

        await second.finish()
        await _until(lambda: third.running)
        await third.finish()

    async def test_each_provider_has_its_own_line(self, slug):
        calls = [_Call(ModelCallSlot(f"{slug}-{n}", 1)) for n in range(2)]
        await _until(lambda: all(call.running for call in calls))
        for call in calls:
            await call.finish()

    async def test_a_killed_processs_calls_leave_the_line(self, slug, monkeypatch):
        monkeypatch.setattr(model_call_slots, "LEASE_S", 1)
        async with self._joined(ModelCallSlot(slug, 1)), self._joined(ModelCallSlot(slug, 1)):
            call = _Call(ModelCallSlot(slug, 1))
            await asyncio.sleep(0.3)
            assert not call.running
            await _until(lambda: call.running)
            await call.finish()

    async def test_a_running_call_outlives_its_first_lease(self, slug, monkeypatch):
        monkeypatch.setattr(model_call_slots, "LEASE_S", 1)
        monkeypatch.setattr(model_call_slots, "RENEW_INTERVAL_S", 0.1)
        running = _Call(ModelCallSlot(slug, 1))
        await _until(lambda: running.running)
        waiting = _Call(ModelCallSlot(slug, 1))
        await asyncio.sleep(1.3)
        assert running.running
        assert not waiting.running

        await running.finish()
        await _until(lambda: waiting.running)
        await waiting.finish()

    async def test_a_sync_call_shares_the_line(self, slug, monkeypatch):
        monkeypatch.setattr(model_call_slots, "LEASE_S", 1)
        monkeypatch.setattr(model_call_slots, "RENEW_INTERVAL_S", 0.1)
        release = asyncio.Event()
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def sync_call() -> None:
            with ModelCallSlot(slug, 1).held():
                loop.call_soon_threadsafe(started.set)
                asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=5)

        sync_task = asyncio.create_task(asyncio.to_thread(sync_call))
        await started.wait()
        waiting = _Call(ModelCallSlot(slug, 1))
        await asyncio.sleep(1.3)
        assert not waiting.running

        release.set()
        await sync_task
        await _until(lambda: waiting.running)
        await waiting.finish()
