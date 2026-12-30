import asyncio

import pytest

from automation.agent.setup_progress import SetupOutcome, SetupProgress, SetupStep, StepState


@pytest.fixture
def clock(monkeypatch):
    """The time in ms the list reads; a test moves it on by setting ``clock.now``."""

    class Clock:
        now = 1_000

    monkeypatch.setattr("automation.agent.setup_progress.now_ms", lambda: Clock.now)
    return Clock


@pytest.fixture
def sent():
    return []


@pytest.fixture
def progress(clock, sent):
    async def _record(listing):
        sent.append(listing)

    return SetupProgress(_record)


def _states(listing: dict) -> dict[str, str]:
    return {step["id"]: step["state"] for step in listing["steps"]}


class TestPlan:
    async def test_the_list_opens_whole(self, progress, sent):
        await progress.start(SetupStep.CONNECT, count=2)
        assert sent == []

        await progress.plan({SetupStep.CLONE: {"repos": ["shop"], "ref": "main"}, SetupStep.CONNECT: {"count": 2}})

        assert sent == [
            {
                "started_at": 1_000,
                "ended_at": None,
                "outcome": None,
                "steps": [
                    {
                        "id": "clone",
                        "state": "pending",
                        "started_at": None,
                        "ended_at": None,
                        "repos": ["shop"],
                        "ref": "main",
                    },
                    {"id": "connect", "state": "running", "started_at": 1_000, "ended_at": None, "count": 2},
                ],
            }
        ]

    async def test_a_later_plan_adds_steps_at_the_end_and_updates_the_others(self, progress, sent):
        await progress.plan({SetupStep.WAKE: {}, SetupStep.CONNECT: {}})
        await progress.plan({SetupStep.CLONE: {"ref": "main"}, SetupStep.WAKE: {"reason": "gone"}})

        assert list(_states(sent[-1])) == ["wake", "connect", "clone"]
        assert sent[-1]["steps"][0]["reason"] == "gone"


class TestStep:
    async def test_it_runs_then_is_done(self, progress, sent, clock):
        await progress.plan({SetupStep.COPY: {}})

        async with progress.step(SetupStep.COPY):
            assert _states(sent[-1]) == {"copy": "running"}
            clock.now = 3_500

        [step] = sent[-1]["steps"]
        assert (step["state"], step["started_at"], step["ended_at"]) == ("done", 1_000, 3_500)

    async def test_the_body_can_end_it_another_way(self, progress, sent):
        await progress.plan({SetupStep.CONNECT: {}})

        async with progress.step(SetupStep.CONNECT):
            await progress.finish(SetupStep.CONNECT, StepState.GAP, missing=["sentry"])

        [step] = sent[-1]["steps"]
        assert (step["state"], step["missing"]) == ("gap", ["sentry"])

    async def test_an_error_fails_it_without_its_text(self, progress, sent):
        await progress.plan({SetupStep.START: {}})

        with pytest.raises(RuntimeError):
            async with progress.step(SetupStep.START):
                raise RuntimeError("secret-host refused")

        assert _states(sent[-1]) == {"start": "failed"}
        assert "secret-host" not in str(sent)

    async def test_a_cancellation_leaves_it_for_the_end_to_stop(self, progress, sent, clock):
        await progress.plan({SetupStep.START: {}})

        with pytest.raises(asyncio.CancelledError):
            async with progress.step(SetupStep.START):
                raise asyncio.CancelledError
        assert _states(sent[-1]) == {"start": "running"}

        clock.now = 4_000
        await progress.end(SetupOutcome.STOPPED)
        [step] = sent[-1]["steps"]
        assert (step["state"], step["ended_at"]) == ("stopped", 4_000)

    async def test_one_that_stays_open_is_ended_by_later_work(self, progress, sent, clock):
        await progress.plan({SetupStep.CLONE: {}})

        async with progress.step(SetupStep.CLONE, stays_open=True):
            pass
        assert _states(sent[-1]) == {"clone": "running"}

        async with progress.step(SetupStep.CLONE):
            clock.now = 2_000
        [step] = sent[-1]["steps"]
        assert (step["state"], step["started_at"], step["ended_at"]) == ("done", 1_000, 2_000)

    async def test_one_that_resumes_adds_to_the_time_it_took(self, progress, sent, clock):
        await progress.plan({SetupStep.WAKE: {}})
        clock.now = 3_000
        await progress.add_done(SetupStep.CLONE, since=1_000)
        clock.now = 10_000

        async with progress.step(SetupStep.CLONE):
            clock.now = 11_000

        clone = sent[-1]["steps"][0]
        assert clone["ended_at"] - clone["started_at"] == 3_000


class TestAddDone:
    async def test_it_goes_ahead_of_the_others(self, progress, sent):
        await progress.plan({SetupStep.WAKE: {}, SetupStep.UPDATE: {}})
        await progress.add_done(SetupStep.CLONE, since=400, ref="main")

        assert _states(sent[-1]) == {"clone": "done", "wake": "pending", "update": "pending"}
        assert (sent[-1]["steps"][0]["started_at"], sent[-1]["steps"][0]["ended_at"]) == (400, 1_000)


class TestDrop:
    async def test_the_steps_leave_the_list(self, progress, sent):
        await progress.plan({SetupStep.WAKE: {}, SetupStep.CONNECT: {}, SetupStep.UPDATE: {}})
        await progress.drop(SetupStep.WAKE, SetupStep.UPDATE)

        assert _states(sent[-1]) == {"connect": "pending"}
        assert not progress.lists(SetupStep.WAKE)


class TestEnd:
    async def test_it_closes_the_list_once(self, progress, sent, clock):
        await progress.plan({SetupStep.CLONE: {}})
        clock.now = 9_000
        await progress.end(SetupOutcome.READY)
        clock.now = 20_000
        await progress.end(SetupOutcome.FAILED)
        await progress.start(SetupStep.CLONE)
        await progress.plan({SetupStep.COPY: {}})

        assert (sent[-1]["outcome"], sent[-1]["ended_at"]) == ("ready", 9_000)
        assert _states(sent[-1]) == {"clone": "pending"}

    @pytest.mark.parametrize(
        ("error", "outcome"),
        [
            pytest.param(RuntimeError(), "failed", id="error"),
            pytest.param(asyncio.CancelledError(), "stopped", id="stop"),
        ],
    )
    async def test_an_error_says_how_it_ended_and_a_list_without_steps_is_still_sent(
        self, progress, sent, error, outcome
    ):
        await progress.end_with(error)

        assert [(listing["outcome"], listing["steps"]) for listing in sent] == [(outcome, [])]

    async def test_the_step_that_failed_stays_apart_from_those_it_cut_short(self, progress, sent):
        await progress.plan({SetupStep.CLONE: {}, SetupStep.CONNECT: {}, SetupStep.START: {}})
        await progress.start(SetupStep.CONNECT)
        with pytest.raises(RuntimeError):
            async with progress.step(SetupStep.CLONE):
                raise RuntimeError
        await progress.end(SetupOutcome.FAILED)

        assert _states(sent[-1]) == {"clone": "failed", "connect": "stopped", "start": "pending"}


class TestAddMissing:
    async def test_it_changes_a_list_that_has_ended_and_keeps_it_again(self, sent, clock):
        kept = []

        async def record(listing):
            sent.append(listing)

        async def keep(listing):
            kept.append(listing)

        progress = SetupProgress(record, on_end=keep)
        await progress.plan({SetupStep.COPY: {}})
        await progress.end(SetupOutcome.READY)
        for names in (["demo"], ["demo"], ["demo", "other"]):
            await progress.add_missing(SetupStep.HOOKS, names)

        assert [listing["steps"][-1].get("missing") for listing in kept] == [None, ["demo"], ["demo", "other"]]
        assert sent[-1] == kept[-1]
        assert (kept[-1]["outcome"], _states(kept[-1])["hooks"]) == ("ready", "gap")

    async def test_it_joins_the_names_a_running_list_has(self, progress, sent):
        await progress.plan({SetupStep.COPY: {}})
        await progress.add_missing(SetupStep.HOOKS, ["demo"])
        await progress.add_missing(SetupStep.HOOKS, ["other"])

        assert (sent[-1]["steps"][-1]["missing"], sent[-1]["outcome"]) == (["demo", "other"], None)


class TestSending:
    async def test_an_unchanged_list_is_not_sent_again(self, progress, sent):
        await progress.plan({SetupStep.CLONE: {}})
        await progress.finish(SetupStep.CLONE)
        await progress.drop(SetupStep.WAKE)

        assert len(sent) == 1

    async def test_the_newest_list_is_the_last_one_sent(self, clock):
        sent, first = [], asyncio.Event()

        async def _slow_first(listing):
            if not sent:
                first.set()
                await asyncio.sleep(0.01)
            sent.append(_states(listing))

        progress = SetupProgress(_slow_first)
        planning = asyncio.create_task(progress.plan({SetupStep.CLONE: {}}))
        await first.wait()
        await asyncio.gather(planning, progress.start(SetupStep.CLONE), progress.finish(SetupStep.CLONE))

        assert sent[-1] == {"clone": "done"}

    async def test_a_failed_send_is_logged_and_stops_the_sending_not_the_run(self, clock, caplog):
        calls = []

        async def _fail(listing):
            calls.append(listing)
            raise ConnectionError("redis is gone")

        progress = SetupProgress(_fail)
        with caplog.at_level("ERROR", logger="daiv.agent"):
            await progress.plan({SetupStep.CLONE: {}})
            await progress.start(SetupStep.CLONE)

        assert len(calls) == 1
        assert _states(progress.as_dict()) == {"clone": "running"}
        assert "Could not send a run's setup steps" in caplog.text
