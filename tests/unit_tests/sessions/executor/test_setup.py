import asyncio
import uuid
from contextlib import nullcontext
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import HumanMessage
from mcp_connectors.services import RuntimeServers
from plugins.conf import settings as plugins_settings
from plugins.runs import RunPlugin
from sessions.executor.lock import Held
from sessions.executor.run import RunStoppedError, execute_run
from sessions.executor.spec import RunHooks
from sessions.models import Run, SessionOrigin

from automation.agent.hooks.answers import HookAnswer
from automation.agent.hooks.events import PostToolUse, PreToolUse
from automation.agent.hooks.tools import ToolCall
from automation.agent.mcp.toolkits import McpListing
from automation.agent.workspace.plugin_roots import PluginRoots
from tests.unit_tests.automation.agent.hooks.container import hook_plugin, result_hook, tool_hook
from tests.unit_tests.conftest import FakeSandboxClient, sandbox_spec
from tests.unit_tests.plugins.helpers import plugin_json, read
from tests.unit_tests.sessions.conftest import amake_job_session
from tests.unit_tests.sessions.executor.conftest import (
    agent_stack,
    disk_ctx,
    make_spec,
    sandbox_ctx,
    stub_agent,
    stub_repo,
)


def _without_hooks() -> RunPlugin:
    return RunPlugin("plain", "b" * 96, read(plugin_json(name="plain")), plugin_id=3)


def _warm(client: FakeSandboxClient) -> dict:
    return {
        "session_id": client.add_running_session("sess-1"),
        "sandbox_fingerprint": sandbox_spec(name="Python").fingerprint,
    }


class _Watch:
    """The lists one run sends."""

    def __init__(self) -> None:
        self.lists: list[dict] = []
        self.hooks = RunHooks(on_setup=self._record)

    async def _record(self, listing: dict) -> None:
        self.lists.append(listing)

    @property
    def opened(self) -> list[str]:
        return [step["id"] for step in self.lists[0]["steps"]]

    @property
    def ended(self) -> list[tuple[str, str]]:
        return [(step["id"], step["state"]) for step in self.lists[-1]["steps"]]

    @property
    def outcome(self) -> str | None:
        return self.lists[-1]["outcome"]

    def step(self, step_id: str) -> dict:
        return next(step for step in self.lists[-1]["steps"] if step["id"] == step_id)


@pytest.fixture
def watch() -> _Watch:
    return _Watch()


class TestFirstMessage:
    async def test_it_clones_connects_starts_and_copies(self, watch):
        with agent_stack(stub_agent(), ctx=sandbox_ctx(FakeSandboxClient.opened())):
            await execute_run(make_spec(), watch.hooks)

        assert watch.opened == ["clone", "connect", "start", "copy"]
        assert watch.ended == [("clone", "done"), ("connect", "done"), ("start", "done"), ("copy", "done")]
        assert watch.outcome == "ready"
        assert (watch.step("clone")["repos"], watch.step("clone")["ref"]) == (["repo"], "main")
        assert watch.step("connect")["count"] == 1
        assert watch.step("start")["env"] == "Python"

    async def test_without_a_sandbox_it_clones_and_connects(self, watch):
        with agent_stack(stub_agent(), ctx=disk_ctx(repo=stub_repo(ref="develop"))):
            await execute_run(make_spec(ref=None), watch.hooks)

        assert watch.ended == [("clone", "done"), ("connect", "done")]
        assert watch.step("clone")["ref"] == "develop"

    async def test_without_servers_nothing_connects(self, watch):
        with agent_stack(stub_agent()) as stack:
            stack.build_servers.return_value = RuntimeServers([], [])
            await execute_run(make_spec(), watch.hooks)

        assert watch.ended == [("clone", "done")]

    async def test_a_command_that_needs_no_sandbox_drops_its_steps(self, watch):
        with agent_stack(stub_agent(), ctx=sandbox_ctx(FakeSandboxClient.opened())):
            await execute_run(make_spec(input_messages=(HumanMessage(content="/help"),)), watch.hooks)

        assert watch.opened == ["clone", "connect", "start", "copy"]
        assert watch.ended == [("clone", "done"), ("connect", "done")]


class TestFollowUp:
    async def test_it_wakes_connects_and_updates(self, watch):
        client = FakeSandboxClient.opened()
        ctx = sandbox_ctx(client, clone_seconds=None, current_ref="feat/x")

        with agent_stack(stub_agent(), ctx=ctx, checkpointed=_warm(client)) as stack:
            stack.fast_forward.return_value = "advanced"
            await execute_run(make_spec(), watch.hooks)

        assert watch.opened == ["wake", "connect", "update"]
        assert watch.ended == [("wake", "done"), ("connect", "done"), ("update", "done")]
        assert (watch.step("update")["ref"], watch.step("update")["result"]) == ("feat/x", "advanced")

    async def test_a_branch_it_could_not_fetch_is_a_gap(self, watch):
        client = FakeSandboxClient.opened()
        with agent_stack(
            stub_agent(), ctx=sandbox_ctx(client, clone_seconds=None), checkpointed=_warm(client)
        ) as stack:
            stack.fast_forward.return_value = "unreachable"
            await execute_run(make_spec(), watch.hooks)

        assert (watch.step("update")["state"], watch.step("update")["result"]) == ("gap", "unreachable")
        assert watch.outcome == "ready"

    async def test_a_detached_checkout_has_nothing_to_update(self, watch):
        client = FakeSandboxClient.opened()
        ctx = sandbox_ctx(client, clone_seconds=None, head_detached=True)
        with agent_stack(stub_agent(), ctx=ctx, checkpointed=_warm(client)):
            await execute_run(make_spec(), watch.hooks)

        assert watch.ended == [("wake", "done"), ("connect", "done")]

    async def test_a_clone_it_needed_all_the_same_comes_first(self, watch):
        client = FakeSandboxClient.opened()
        with agent_stack(stub_agent(), ctx=sandbox_ctx(client), checkpointed=_warm(client)):
            await execute_run(make_spec(), watch.hooks)

        assert [step for step, _ in watch.ended] == ["clone", "wake", "connect", "update"]

    async def test_only_the_repositories_it_cloned_are_named(self, watch):
        client = FakeSandboxClient.opened()
        ctx = sandbox_ctx(client, clone_seconds=None)
        ctx.repos = (ctx.repo, stub_repo(repo_id="owner/lib", ref="next"))
        with agent_stack(stub_agent(), ctx=ctx, checkpointed=_warm(client)):
            await execute_run(make_spec(), watch.hooks)

        assert (watch.step("clone")["repos"], watch.step("clone")["ref"]) == (["lib"], "next")

    async def test_a_sandbox_that_is_gone_brings_in_the_steps_of_a_new_one(self, watch):
        client = FakeSandboxClient.opened()
        with agent_stack(
            stub_agent(), ctx=sandbox_ctx(client, clone_seconds=None), checkpointed={"session_id": "missing"}
        ):
            await execute_run(make_spec(), watch.hooks)

        assert watch.opened == ["wake", "connect", "update"]
        assert watch.ended == [
            ("wake", "skipped"),
            ("connect", "done"),
            ("clone", "done"),
            ("start", "done"),
            ("copy", "done"),
        ]


class TestKeeping:
    async def test_a_list_the_caller_asked_for_is_not_sent_to_the_stream(self, watch):
        with agent_stack(stub_agent()) as stack:
            await execute_run(make_spec(lock=Held(holder_id="h-1")), watch.hooks)

        assert (watch.outcome, stack.setups) == ("ready", [])

    async def test_a_background_run_sends_its_steps_to_its_stream(self):
        with agent_stack(stub_agent()) as stack:
            await execute_run(make_spec(lock=Held(holder_id="h-1")))

        assert {run_id for run_id, _ in stack.setups} == {"h-1"}
        assert [listing["outcome"] for _, listing in stack.setups][-2:] == [None, "ready"]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("error", [None, RuntimeError("no such model")], ids=["ready", "failed"])
    async def test_the_finished_list_is_kept_on_the_run(self, watch, error):
        thread_id = await amake_job_session()
        run = await Run.objects.acreate(session_id=thread_id, trigger_type=SessionOrigin.UI_JOB, repo_id="owner/repo")

        with agent_stack(stub_agent()) as stack, pytest.raises(RuntimeError) if error else nullcontext():
            stack.create_agent.side_effect = error
            await execute_run(make_spec(thread_id=thread_id, run_id=str(run.pk)), watch.hooks)

        await run.arefresh_from_db()
        assert run.setup == watch.lists[-1]
        assert run.setup["outcome"] == ("failed" if error else "ready")

    async def test_a_list_that_cannot_be_kept_leaves_the_run_going(self, caplog):
        with agent_stack(stub_agent()), patch.object(Run.objects, "filter", side_effect=RuntimeError("db down")):
            await execute_run(make_spec(run_id=str(uuid.uuid4())))

        assert "failed to record the setup steps" in caplog.text


class TestHooks:
    """The **Hooks** step names the plugins whose hooks the run goes on without."""

    PLUGINS = (hook_plugin("demo", "true"), hook_plugin("other", "true", plugin_id=2), _without_hooks())

    async def _ended(self, watch, ctx, plugins=PLUGINS, unplaced=(), **spec) -> list[str] | None:
        ctx.plugins = plugins
        place = AsyncMock(side_effect=lambda self, plugins: setattr(self, "unplaced", unplaced))
        with (
            agent_stack(stub_agent(), ctx=ctx),
            patch.object(PluginRoots, "aplace", lambda roots, plugins: place(roots, plugins)),
        ):
            await execute_run(make_spec(**spec), watch.hooks)
        assert watch.outcome == "ready"
        steps = {step["id"]: step for step in watch.lists[-1]["steps"]}
        if "hooks" not in steps:
            return None
        assert (steps["hooks"]["state"], steps["hooks"]["started_at"]) == ("gap", None)
        return steps["hooks"]["missing"]

    async def test_a_run_without_a_sandbox_runs_none(self, watch):
        assert await self._ended(watch, disk_ctx(repo=stub_repo())) == ["demo", "other"]

    async def test_a_plugin_that_could_not_be_placed_is_named_alone(self, watch):
        ctx = sandbox_ctx(FakeSandboxClient.opened())

        assert await self._ended(watch, ctx, unplaced=(self.PLUGINS[1], self.PLUGINS[2])) == ["other"]

    async def test_the_switch_turns_all_off(self, watch, monkeypatch):
        monkeypatch.setattr(plugins_settings, "HOOKS_ENABLED", False)

        assert await self._ended(watch, sandbox_ctx(FakeSandboxClient.opened())) == ["demo", "other"]

    async def test_a_run_that_runs_them_has_no_step(self, watch):
        assert await self._ended(watch, sandbox_ctx(FakeSandboxClient.opened())) is None

    async def test_a_builtin_slash_command_has_no_step(self, watch):
        command = (HumanMessage(content="/help"),)

        assert await self._ended(watch, sandbox_ctx(FakeSandboxClient.opened()), input_messages=command) is None

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        ("event", "hook"),
        [(PreToolUse, tool_hook("true")), (PostToolUse, result_hook("true"))],
        ids=["before", "after"],
    )
    async def test_a_plugin_whose_hook_keeps_timing_out_is_named_during_the_run(self, watch, monkeypatch, event, hook):
        late = HookAnswer(143, timed_out=True)
        monkeypatch.setattr("automation.agent.hooks.command.HookCommand.answers", lambda *_a, **_k: {0: late})
        thread_id = await amake_job_session()
        run = await Run.objects.acreate(session_id=thread_id, trigger_type=SessionOrigin.UI_JOB, repo_id="owner/repo")
        agent, before = stub_agent(), []
        call = ToolCall(MagicMock(), "ls", {"path": "/workspace"})

        with agent_stack(agent, ctx=sandbox_ctx(FakeSandboxClient.opened())) as stack:

            async def _invoke(*_args, **_kwargs):
                before.extend(watch.ended)
                hooks = stack.create_agent.call_args.kwargs["workspace"].hooks
                for number in range(4):
                    await hooks.arun(event(thread_id, call, f"call-{number}"), [hook_plugin("slow", hook)], run_id=None)
                return {"messages": [MagicMock(content="done")]}

            agent.ainvoke = _invoke
            await execute_run(make_spec(thread_id=thread_id, run_id=str(run.pk)), watch.hooks)

        await run.arefresh_from_db()
        assert ("hooks", "gap") not in before
        assert (watch.step("hooks")["missing"], watch.outcome) == (["slow"], "ready")
        assert run.setup == watch.lists[-1]


class TestEndings:
    async def test_a_server_that_did_not_connect_is_named(self, watch):
        with agent_stack(stub_agent()) as stack:
            stack.list_tools.return_value = McpListing([], ["sentry"])
            await execute_run(make_spec(), watch.hooks)

        assert (watch.step("connect")["state"], watch.step("connect")["missing"]) == ("gap", ["sentry"])
        assert watch.outcome == "ready"

    @pytest.mark.parametrize(
        ("servers", "failed", "count", "missing"),
        [
            ([("sentry", MagicMock())], ["sentry"], 2, ["plugin:devkit:docs", "sentry"]),
            ([], [], 1, ["plugin:devkit:docs"]),
        ],
        ids=["beside-one-that-failed", "alone"],
    )
    async def test_a_server_that_cannot_load_is_named_too(self, watch, servers, failed, count, missing):
        with agent_stack(stub_agent()) as stack:
            stack.build_servers.return_value = RuntimeServers(servers, ["plugin:devkit:docs"])
            stack.list_tools.return_value = McpListing([], failed)
            await execute_run(make_spec(), watch.hooks)

        connect = watch.step("connect")
        assert (connect["state"], connect["count"], connect["missing"]) == ("gap", count, missing)
        assert watch.outcome == "ready"

    async def test_the_steps_end_before_the_agent_starts(self, watch):
        agent, outcomes = stub_agent(), []

        async def _invoke(*_args, **_kwargs):
            outcomes.append(watch.outcome)
            raise RuntimeError("the agent failed")

        agent.ainvoke = _invoke
        with agent_stack(agent), pytest.raises(RuntimeError, match="the agent failed"):
            await execute_run(make_spec(), watch.hooks)

        assert (outcomes, watch.outcome) == (["ready"], "ready")

    async def test_a_failed_step_ends_the_setup_before_the_sandbox_is_released(self, watch):
        client = FakeSandboxClient.opened()
        outcome_at_release = []
        close_session = client.close_session

        async def _close(session_id, *, force=False):
            outcome_at_release.append(watch.outcome)
            await close_session(session_id, force=force)

        client.close_session = _close
        with (
            agent_stack(stub_agent(), ctx=sandbox_ctx(client)) as stack,
            pytest.raises(RuntimeError, match="no such model"),
        ):
            stack.create_agent.side_effect = RuntimeError("no such model")
            await execute_run(make_spec(), watch.hooks)

        assert outcome_at_release == ["failed"]
        assert watch.outcome == "failed"

    async def test_a_clone_that_fails_is_the_step_that_failed(self, watch):
        failing = MagicMock(side_effect=RuntimeError("no such repository"))
        with agent_stack(stub_agent(), context=failing), pytest.raises(RuntimeError, match="no such repository"):
            await execute_run(make_spec(), watch.hooks)

        assert (watch.step("clone")["state"], watch.outcome) == ("failed", "failed")

    async def test_a_stop_while_it_gets_ready_leaves_the_setup_stopped(self, watch, monkeypatch):
        monkeypatch.setattr("sessions.executor.run.STOP_POLL_INTERVAL_S", 0.01)
        preparing = asyncio.Event()

        async def _hang(*_args):
            preparing.set()
            await asyncio.Event().wait()

        async def _should_stop():
            return preparing.is_set()

        with agent_stack(stub_agent()) as stack, pytest.raises(RunStoppedError):
            stack.fast_forward.side_effect = _hang
            await asyncio.wait_for(execute_run(make_spec(), watch.hooks, should_stop=_should_stop), timeout=5)

        assert watch.outcome == "stopped"
