import asyncio
import dataclasses
import json
import uuid
from contextlib import asynccontextmanager, contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, Mock, call, patch

from django.contrib.sites.models import Site
from django.core.files.storage import InMemoryStorage
from django.urls import reverse

import pytest
from langchain_core.callbacks.manager import adispatch_custom_event
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError
from redisvl.exceptions import RedisSearchError
from sessions.archive import ArchiveRestoreError
from sessions.artifacts import RunArtifactStore, aresolve_active_run
from sessions.executor.acted import stamp_first_tool_call
from sessions.executor.lock import (
    Held,
    NoLock,
    SessionLockLostError,
    SessionLockTimeoutError,
    Wait,
    WorkerShutdownError,
)
from sessions.executor.run import (
    PersonRepoAccess,
    RunStoppedError,
    SubmoduleHints,
    _record_publish_result,
    _until_stopped,
    execute_run,
    stream_run,
)
from sessions.executor.spec import RunHooks
from sessions.inbox.ownership import Ownerships
from sessions.models import Run, RunStatus, Session, SessionOrigin, SpendRecord
from skills.catalog import CatalogSkill, SkillCatalog, SkillOrigin
from skills.models import Skill, SkillScope

from automation.agent.agent_settings import RunOverrides, resolve_agent_settings
from automation.agent.events import PUBLISH_RESULT_EVENT, publish_result_payload, repo_publish_payload
from automation.agent.git_state import RepoPublish
from automation.agent.hooks.replies import PromptHooksNeverStartedError
from automation.agent.mcp.toolkits import McpListing
from automation.agent.provider_errors import tag_provider_failure
from automation.agent.publishers import PublishOutcome
from automation.agent.questions import render_questions
from automation.agent.references import ExternalRef
from automation.agent.session_links import SessionLinks
from automation.agent.validators import AgentConfigurationError
from automation.agent.workspace.browser import SandboxBrowser
from automation.agent.workspace.disk import DiskWorkspace
from automation.agent.workspace.git_manager import GitManager
from automation.agent.workspace.git_runners import LocalGitRunner
from automation.agent.workspace.sandbox import SandboxWorkspace
from automation.agent.workspace.session import SandboxSession
from codebase.base import MergeRequest, MergeRequestDiffStats, Scope, User
from codebase.clients.base import GitEgressCredential
from codebase.models import MergeHistorySync
from codebase.repo_config import RepositoryConfig
from core.constants import INTERRUPTED_MESSAGE, PROMPT_HOOKS_NEVER_STARTED_MESSAGE
from core.provider_failures import ProviderFailure, failure_message
from core.redis import SOCKET_TIMEOUT_S
from core.sandbox.schemas import SandboxCapabilities
from tests.unit_tests.automation.agent.conftest import make_merge_request
from tests.unit_tests.conftest import (
    SAMPLE_QUESTION_PAYLOAD,
    FakeSandboxClient,
    FakeWorkspace,
    agent_settings,
    ask_user_question_messages,
    folder_catalog,
    sandbox_spec,
    site_snapshot,
    write_skill,
)
from tests.unit_tests.plugins.helpers import plugin_json, run_plugin, skill
from tests.unit_tests.sessions.conftest import active_holder, amake_job_session
from tests.unit_tests.sessions.executor.conftest import (
    SITE_URL,
    agent_stack,
    disk_ctx,
    make_spec,
    resolved_to,
    sandbox_ctx,
)
from tests.unit_tests.sessions.executor.conftest import stub_agent as _agent

MR = {"merge_request_id": 7, "source_branch": "feat/published"}


def _session_links(thread_id: str) -> SessionLinks:
    return SessionLinks(
        detail=SITE_URL + reverse("session_detail", kwargs={"thread_id": thread_id}),
        merge_request=SITE_URL + reverse("session_merge_request", kwargs={"thread_id": thread_id}),
    )


async def test_an_uploaded_skill_without_its_files_is_logged_and_the_run_goes_on(caplog):
    lost = CatalogSkill("security-audit", SkillOrigin.UPLOADED, "Audits", Mock(), has_files=False)

    with agent_stack(_agent()) as stack, caplog.at_level("ERROR", logger="daiv.sessions"):
        stack.skills_for.return_value = SkillCatalog((lost,))
        await execute_run(make_spec())

    [record] = caplog.records
    assert "'security-audit'" in record.getMessage()


@pytest.mark.django_db(transaction=True)
async def test_a_run_loads_the_skills_of_whom_it_acts_for(
    skill_roots, member_user, admin_user, service_account, monkeypatch
):
    monkeypatch.setattr("skills.catalog.SkillArchive.is_missing", lambda digest: False)
    for owner, name in ((None, "shared"), (member_user, "mine"), (admin_user, "theirs")):
        scope = SkillScope.GLOBAL if owner is None else SkillScope.USER
        await Skill.objects.acreate(name=name, scope=scope, user=owner, size_bytes=1, file_count=1)

    # ``agent_stack`` patches the method itself.
    for_user = SkillCatalog.for_user
    loaded = []
    for person in (member_user.pk, None, service_account.pk):
        with agent_stack(_agent()) as stack:
            stack.skills_for.side_effect = for_user
            await execute_run(make_spec(acting_user_id=person))
            loaded.append(set(stack.context_kwargs["skills"].loading))

    assert loaded == [{"shared", "mine"}, {"shared"}, {"shared"}]


async def test_it_builds_the_context_and_the_agent_from_the_spec():
    agent = _agent()
    refs = (ExternalRef(key="PROJ-1", provider="jira"),)
    run_id = str(uuid.uuid4())
    spec = make_spec(
        ref="feat/x",
        agent_model="openrouter:z-ai/glm-5.2",
        agent_thinking_level="low",
        sandbox_env_id="env-1",
        acting_user_id=7,
        mcp_overrides={"sentry": "off"},
        references=refs,
        extra_metadata={"ref": "feat/x"},
        run_id=run_id,
        input_messages=(HumanMessage(content="hi", id="m"),),
    )

    with agent_stack(agent) as stack:
        await execute_run(spec)

    access = stack.context_kwargs.pop("access")
    assert (stack.context_kwargs.pop("submodule_branches"), stack.context_kwargs.pop("submodule_pins")) == ({}, {})
    assert stack.context_kwargs == {
        "repo_id": "owner/repo",
        "scope": Scope.GLOBAL,
        "ref": "feat/x",
        "issue": None,
        "merge_request": None,
        "fallback_ref_on_missing": False,
        "extra_repos": [],
        "sandbox_spec": stack.build_spec.return_value,
        "acting_user_id": 7,
        "plugins": stack.plugins_for.return_value,
        "skills": stack.skills_for.return_value,
        "run_id": run_id,
        "references": refs,
        "defer_clone": False,
        "message_ids": frozenset({"m"}),
    }
    assert isinstance(access, PersonRepoAccess)
    stack.build_spec.assert_awaited_once_with("env-1")
    stack.snapshot.assert_called_once_with()
    stack.resolve.assert_called_once_with(
        site=stack.site,
        repo=stack.ctx.config,
        run=RunOverrides(agent_model="openrouter:z-ai/glm-5.2", agent_thinking_level="low"),
    )
    stack.plugins_for.assert_called_once_with(7)
    stack.skills_for.assert_called_once_with(7)
    stack.build_servers.assert_called_once_with(7, {"sentry": "off"}, stack.context_kwargs["plugins"])
    stack.list_tools.assert_awaited_once_with(stack.build_servers.return_value.servers)
    stack.create_agent.assert_awaited_once_with(
        settings=stack.resolve.return_value,
        ctx=stack.ctx,
        checkpointer=stack.checkpointer,
        ask_user_enabled=True,
        workspace=ANY,
        artifact_store=ANY,
        tool_media_store=ANY,
        mcp_tools=stack.list_tools.return_value.tools,
        session_links=_session_links(spec.thread_id),
        is_merged=ANY,
        delegator=ANY,
    )
    stack.langsmith.assert_called_once_with(
        stack.ctx,
        trigger="job",
        model="claude-4-7-opus",
        thinking_level="medium",
        agent_name="DAIV Agent",
        extra_metadata={"ref": "feat/x"},
        configurable={"thread_id": spec.thread_id},
    )
    assert agent.ainvoke.call_args.args == ({"messages": list(spec.input_messages)},)
    assert agent.ainvoke.call_args.kwargs == {"config": stack.langsmith.return_value, "context": stack.ctx}


async def test_it_lists_the_mcp_tools_while_the_workspace_is_prepared():
    listing_started, workspace_prepared = asyncio.Event(), asyncio.Event()

    with agent_stack(_agent()) as stack:

        async def _list(servers):
            stack.events.append("listing started")
            listing_started.set()
            await workspace_prepared.wait()
            return McpListing(["listed"], [])

        async def _fast_forward(*args):
            await listing_started.wait()
            stack.events.append("workspace prepared")
            workspace_prepared.set()

        stack.list_tools.side_effect = _list
        stack.fast_forward.side_effect = _fast_forward
        await asyncio.wait_for(execute_run(make_spec()), timeout=5)

    assert stack.events.index("listing started") < stack.events.index("workspace prepared")
    assert stack.create_agent.await_args.kwargs["mcp_tools"] == ["listed"]


async def test_a_run_that_fails_before_its_agent_is_built_cancels_its_mcp_listing():
    cancelled, listing_started = [], asyncio.Event()

    async def _list(servers):
        listing_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def _fast_forward(*args):
        await listing_started.wait()
        raise RuntimeError("fast-forward failed")

    with agent_stack(_agent()) as stack:
        stack.list_tools.side_effect = _list
        stack.fast_forward.side_effect = _fast_forward
        with pytest.raises(RuntimeError, match="fast-forward failed"):
            await asyncio.wait_for(execute_run(make_spec()), timeout=5)

    assert cancelled == [True]
    stack.create_agent.assert_not_awaited()


async def test_session_run_clones_its_extra_repos():
    from automation.agent.context import ExtraRepo

    rows = [SimpleNamespace(repo_id="g/mod", ref="fix-x", sandbox_environment_id=None)]
    spec = make_spec()

    async def _stream(run):
        yield "event"

    with agent_stack(_agent()) as stack:
        stack.load_extra_repos.return_value = rows
        async for _ in stream_run(spec, _stream, should_stop=AsyncMock(return_value=False)):
            pass

    stack.load_extra_repos.assert_awaited_once_with(spec.thread_id)
    assert stack.context_kwargs["extra_repos"] == [ExtraRepo("g/mod", "fix-x")]


async def test_one_shot_run_loads_no_extra_repos():
    with agent_stack(_agent()) as stack:
        await execute_run(make_spec(thread_id=None))

    stack.load_extra_repos.assert_not_awaited()
    assert stack.context_kwargs["extra_repos"] == []


async def test_a_multi_repo_run_without_a_ref_clones_main_on_the_sessions_current_branch():
    spec = make_spec(ref="", fallback_ref_on_missing=True)

    with agent_stack(_agent()) as stack:
        stack.load_extra_repos.return_value = [SimpleNamespace(repo_id="g/mod", ref="", sandbox_environment_id=None)]
        stack.session_ref.return_value = "daiv/fix-1"
        await execute_run(spec)

    stack.session_ref.assert_awaited_once_with(thread_id=spec.thread_id)
    assert stack.context_kwargs["ref"] == "daiv/fix-1"
    stack.reset.assert_awaited_once_with(thread_id=spec.thread_id, new_ref="main")


async def test_a_multi_repo_run_clones_main_on_the_ref_it_was_given():
    """A CI failure on an older merge request of the session runs on that merge request's branch."""
    with agent_stack(_agent()) as stack:
        stack.load_extra_repos.return_value = [SimpleNamespace(repo_id="g/mod", ref="", sandbox_environment_id=None)]
        stack.session_ref.return_value = "daiv/fix-2"
        await execute_run(make_spec(ref="daiv/fix-1"))

    stack.session_ref.assert_not_awaited()
    assert stack.context_kwargs["ref"] == "daiv/fix-1"


async def test_a_single_repo_run_clones_the_ref_it_was_given():
    with agent_stack(_agent()) as stack:
        await execute_run(make_spec(ref="feat/x"))

    stack.session_ref.assert_not_awaited()
    assert stack.context_kwargs["ref"] == "feat/x"


async def test_a_session_run_streams_under_its_slots_holder_id():
    agent = _agent()
    spec = make_spec(lock=Held(holder_id="h-1"))
    resolved = dataclasses.replace(resolved_to("claude-4-7-opus"), recursion_limit=7)

    with agent_stack(agent, resolve=MagicMock(return_value=resolved)) as stack:
        await execute_run(spec)

    (call_,) = stack.live_calls
    assert call_.run_relay.thread_id == spec.thread_id
    assert call_.run_relay.run_id == "h-1"
    assert call_.run_relay._client is stack.build_client.return_value
    assert call_.recursion_limit == 7
    assert call_.graph_input == {"messages": list(spec.input_messages)}
    assert agent.ainvoke.call_args == call(
        {"messages": list(spec.input_messages)}, config=stack.langsmith.return_value, context=stack.ctx
    )


async def test_a_one_shot_run_invokes_without_streaming():
    agent = _agent()

    with agent_stack(agent) as stack:
        await execute_run(make_spec(thread_id=None, lock=NoLock()))

    assert stack.live_calls == []
    agent.ainvoke.assert_awaited_once()


async def test_a_session_run_without_redis_runs_unpublished_and_quietly(caplog):
    agent = _agent()

    with agent_stack(agent) as stack, caplog.at_level("ERROR", logger="daiv.sessions"):
        stack.configured.return_value = False
        await execute_run(make_spec(lock=Held(holder_id="h-1")))

    stack.build_client.assert_not_called()
    assert stack.live_calls == []
    agent.ainvoke.assert_awaited_once()
    assert caplog.records == []


async def test_a_session_run_without_a_relay_still_runs():
    agent = _agent()

    with agent_stack(agent) as stack:
        stack.build_client.side_effect = RuntimeError("requires Redis")
        outcome = await execute_run(make_spec(lock=Held(holder_id="h-1")))

    assert stack.live_calls == []
    agent.ainvoke.assert_awaited_once()
    assert outcome.response_text == "done"


async def test_a_session_run_whose_stream_cannot_open_still_runs():
    agent = _agent()

    with agent_stack(agent) as stack:
        stack.open_stream.return_value = False
        await execute_run(make_spec(lock=Held(holder_id="h-1")))

    assert (stack.live_calls, stack.setups) == ([], [])
    agent.ainvoke.assert_awaited_once()
    stack.build_client.return_value.aclose.assert_awaited_once()


@pytest.mark.parametrize("error", [None, RuntimeError("boom")])
async def test_the_worker_closes_the_redis_client_it_built(error):
    agent = _agent()
    agent.ainvoke = AsyncMock(return_value={"messages": [MagicMock(content="done")]}, side_effect=error)

    with agent_stack(agent) as stack:
        if error is None:
            await execute_run(make_spec(lock=Held(holder_id="h-1")))
        else:
            with pytest.raises(RuntimeError, match="boom"):
                await execute_run(make_spec(lock=Held(holder_id="h-1")))

    stack.build_client.assert_called_once_with(socket_timeout=SOCKET_TIMEOUT_S)
    stack.build_client.return_value.aclose.assert_awaited_once()


async def test_a_failing_relay_close_does_not_fail_a_finished_run():
    agent = _agent()

    with agent_stack(agent) as stack:
        stack.build_client.return_value.aclose.side_effect = RedisTimeoutError("Timed out closing connection")
        outcome = await execute_run(make_spec(lock=Held(holder_id="h-1")))

    assert outcome.response_text == "done"


async def test_a_failing_relay_close_does_not_mask_the_agents_error():
    boom = RuntimeError("boom")
    agent = _agent()
    agent.ainvoke = AsyncMock(side_effect=boom)
    on_failure = AsyncMock()

    with agent_stack(agent) as stack:
        stack.build_client.return_value.aclose.side_effect = RedisTimeoutError("Timed out closing connection")
        with pytest.raises(RuntimeError) as raised:
            await execute_run(make_spec(lock=Held(holder_id="h-1")), RunHooks(on_failure=on_failure))

    assert raised.value is boom
    assert on_failure.await_args.args[0] is boom


async def test_it_returns_the_outcome_and_hands_it_to_on_success():
    agent = _agent(state={"merge_request": None})
    on_success = AsyncMock()
    on_failure = AsyncMock()

    with agent_stack(agent) as stack:
        outcome = await execute_run(make_spec(), RunHooks(on_success=on_success, on_failure=on_failure))

    assert outcome.response_text == "done"
    assert (outcome.agent_result["response"], outcome.agent_result["question"]) == ("done", None)
    assert outcome.snapshot is agent.aget_state.return_value
    agent.aget_state.assert_awaited_once_with(config=stack.langsmith.return_value)
    stack.build_result.assert_called_once_with(
        response="done", usage={}, snapshot=agent.aget_state.return_value, question=None, main_repo_id="owner/repo"
    )
    on_success.assert_awaited_once_with(outcome)
    on_failure.assert_not_awaited()


async def test_each_one_shot_run_checkpoints_in_memory_under_its_own_thread():
    """A one-shot run has no session to resume: its checkpoint stays out of Redis and out of the next run's way."""
    with agent_stack(_agent()) as stack:
        await execute_run(make_spec(thread_id=None))
        await execute_run(make_spec(thread_id=None))

    savers = [call.kwargs["checkpointer"] for call in stack.create_agent.await_args_list]
    threads = [call.kwargs["configurable"]["thread_id"] for call in stack.langsmith.call_args_list]
    assert all(isinstance(saver, InMemorySaver) for saver in savers)
    assert savers[0] is not savers[1]
    assert len({uuid.UUID(thread) for thread in threads}) == 2


@pytest.mark.django_db(transaction=True)
async def test_the_steps_run_in_order_inside_the_slot():
    thread_id = await amake_job_session()
    agent = _agent(state={"merge_request": MR, "published": True})
    spec = make_spec(
        thread_id=thread_id, lock=Wait(holder_id="run-1", timeout_s=1), run_id="run-1", persist_ref=True, arm_watch=True
    )

    with (
        agent_stack(agent) as stack,
        patch("sessions.executor.run._persist_resolved_agent", new=AsyncMock()),
        patch("sessions.executor.run._record_measurements", new=AsyncMock()),
        patch("sessions.executor.run._record_publish_result", new=AsyncMock()),
    ):

        async def _invoke(*_args, **_kwargs):
            stack.events.append(f"invoked holding {await active_holder(thread_id)}")
            return {"messages": [MagicMock(content="done")]}

        async def _on_success(_outcome):
            stack.events.append(f"on_success holding {await active_holder(thread_id)}")

        agent.ainvoke = AsyncMock(side_effect=_invoke)
        await execute_run(spec, RunHooks(on_success=_on_success))

    assert stack.events == [
        "context entered",
        "invoked holding run-1",
        "ref synced",
        "merge request claimed",
        "result built",
        "context exited",
        "on_success holding run-1",
        "stream ended",
    ]
    assert await active_holder(thread_id) is None


def _touch_tool(events: list[str], *, is_async: bool = False):
    def touch(path: str) -> str:
        """Touch ``path``."""
        events.append(f"touched {path}")
        return "ok"

    async def atouch(path: str) -> str:
        """Touch ``path``."""
        return touch(path)

    return tool(atouch if is_async else touch)


def _agent_touching(agent: MagicMock, touch, *paths: str) -> None:
    async def _invoke(*_args, **_kwargs):
        for path in paths:
            await touch.ainvoke({"path": path})
        return {"messages": [MagicMock(content="done")]}

    agent.ainvoke = AsyncMock(side_effect=_invoke)


@contextmanager
def _stamp_writes(events: list[str], *, side_effect=None):
    """The stamp's ``Run`` write, recorded in ``events``."""
    write = AsyncMock(side_effect=side_effect or (lambda **_: events.append("stamped")))
    with patch("sessions.executor.acted.Run") as run_model:
        run_model.objects.filter.return_value.aupdate = write
        yield run_model.objects.filter


@pytest.mark.parametrize("is_async", [False, True], ids=["sync-tool", "async-tool"])
async def test_the_agents_first_tool_call_stamps_the_run_before_the_tool_runs(is_async):
    agent = _agent()

    with agent_stack(agent) as stack:
        _agent_touching(agent, _touch_tool(stack.events, is_async=is_async), "a", "b")
        with _stamp_writes(stack.events) as stamped_rows:
            await execute_run(make_spec(run_id="run-1"))

    assert [event for event in stack.events if event == "stamped" or event.startswith("touched")] == [
        "stamped",
        "touched a",
        "touched b",
    ]
    stamped_rows.assert_called_once_with(pk="run-1", agent_acted_at__isnull=True)


async def test_a_run_whose_agent_called_no_tool_is_never_stamped():
    agent = _agent()

    with agent_stack(agent) as stack, _stamp_writes(stack.events) as stamped_rows:
        await execute_run(make_spec(run_id="run-1"))

    stamped_rows.assert_not_called()


@pytest.mark.parametrize("is_async", [False, True], ids=["sync-tool", "async-tool"])
async def test_a_failed_stamp_fails_the_run_before_the_tool_runs(is_async):
    agent = _agent()

    with agent_stack(agent) as stack:
        _agent_touching(agent, _touch_tool(stack.events, is_async=is_async), "a")
        with (
            _stamp_writes(stack.events, side_effect=RuntimeError("db down")),
            pytest.raises(RuntimeError, match="db down"),
        ):
            await execute_run(make_spec(run_id="run-1"))

    assert "touched a" not in stack.events


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("is_async", [False, True], ids=["sync-tool", "async-tool"])
async def test_the_stamp_lands_on_the_runs_row_and_keeps_the_first_call(is_async):
    run = await Run.objects.acreate(
        session_id=await amake_job_session(), trigger_type=SessionOrigin.API_JOB, repo_id="owner/repo"
    )
    touch = _touch_tool([], is_async=is_async)

    await touch.ainvoke({"path": "outside"})
    with stamp_first_tool_call(None):
        await touch.ainvoke({"path": "unbound"})
    await run.arefresh_from_db()
    assert run.agent_acted_at is None

    with stamp_first_tool_call(str(run.pk)):
        await touch.ainvoke({"path": "a"})
    await run.arefresh_from_db()
    first = run.agent_acted_at
    assert first is not None

    with stamp_first_tool_call(str(run.pk)):
        await touch.ainvoke({"path": "b"})
    await run.arefresh_from_db()
    assert run.agent_acted_at == first


@pytest.mark.django_db(transaction=True)
async def test_a_raising_agent_still_runs_every_finally_step():
    thread_id = await amake_job_session()
    started = asyncio.Event()
    heartbeat_cancelled: list[bool] = []

    async def _heartbeat_loop(*_args):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            heartbeat_cancelled.append(True)
            raise

    async def _invoke(*_args, **_kwargs):
        await asyncio.wait_for(started.wait(), timeout=5)
        raise RuntimeError("agent blew up")

    agent = _agent()
    agent.ainvoke = AsyncMock(side_effect=_invoke)
    on_success = AsyncMock()
    spec = make_spec(thread_id=thread_id, lock=Wait(holder_id="run-1", timeout_s=1), persist_ref=True, arm_watch=True)

    with agent_stack(agent) as stack, patch("sessions.executor.lock._heartbeat_loop", _heartbeat_loop):

        async def _on_failure(exc, *, draft_published, snapshot):
            stack.events.append(
                f"on_failure {exc} draft={draft_published} snapshot={snapshot} holding {await active_holder(thread_id)}"
            )

        with pytest.raises(RuntimeError, match="agent blew up"):
            await execute_run(spec, RunHooks(on_success=on_success, on_failure=_on_failure))

    assert stack.events == [
        "context entered",
        "context exited",
        "on_failure agent blew up draft=False snapshot=None holding run-1",
        "stream ended",
    ]
    assert heartbeat_cancelled == [True]
    assert await active_holder(thread_id) is None
    agent.aget_state.assert_not_awaited()
    stack.persist.assert_not_awaited()
    assert stack.claimed == []
    on_success.assert_not_awaited()


@pytest.mark.django_db(transaction=True)
async def test_a_stop_request_cancels_the_invoke_closes_the_context_and_reaches_on_failure():
    thread_id = await amake_job_session()
    invoked = asyncio.Event()
    cancelled: list[bool] = []

    async def _invoke(*_args, **_kwargs):
        invoked.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def _should_stop():
        return invoked.is_set()

    agent = _agent()
    agent.ainvoke = AsyncMock(side_effect=_invoke)
    spec = make_spec(thread_id=thread_id, lock=Wait(holder_id="run-1", timeout_s=1), recover_draft=True)

    with (
        agent_stack(agent) as stack,
        patch("sessions.executor.run.STOP_POLL_INTERVAL_S", 0.01),
        patch("sessions.executor.run.recover_draft", AsyncMock()) as recover,
    ):

        async def _on_failure(exc, *, draft_published, snapshot):
            stack.events.append(f"on_failure {type(exc).__name__} holding {await active_holder(thread_id)}")

        with pytest.raises(RunStoppedError):
            await execute_run(spec, RunHooks(on_failure=_on_failure), should_stop=_should_stop)

    assert cancelled == [True]
    assert stack.events == [
        "context entered",
        "context exited",
        "on_failure RunStoppedError holding run-1",
        "stream ended",
    ]
    assert await active_holder(thread_id) is None
    recover.assert_not_awaited()


async def test_a_stop_requested_before_the_run_starts_never_reaches_the_agent():
    agent = _agent()
    on_failure = AsyncMock()

    async def _should_stop():
        await asyncio.sleep(0)
        return True

    with agent_stack(agent) as stack, pytest.raises(RunStoppedError):
        await execute_run(make_spec(), RunHooks(on_failure=on_failure), should_stop=_should_stop)

    agent.ainvoke.assert_not_awaited()
    stack.build_spec.assert_not_awaited()
    assert stack.events == []
    on_failure.assert_awaited_once()


async def test_an_invoke_that_ends_while_the_stop_is_asked_keeps_its_outcome():
    release, finished = asyncio.Event(), asyncio.Event()
    answers = iter([False, True])

    async def _invoke():
        await release.wait()
        finished.set()
        return "outcome"

    async def _should_stop():
        stop = next(answers)
        if stop:
            release.set()
            await finished.wait()
            await asyncio.sleep(0)
        return stop

    with patch("sessions.executor.run.STOP_POLL_INTERVAL_S", 0.01):
        assert await _until_stopped(_invoke, "thread-1", _should_stop) == "outcome"


async def test_a_run_never_asked_to_stop_returns_its_outcome():
    should_stop = AsyncMock(return_value=False)

    with agent_stack(_agent(state={"merge_request": None})):
        outcome = await execute_run(make_spec(), should_stop=should_stop)

    assert outcome.response_text == "done"
    should_stop.assert_awaited()


@pytest.mark.django_db(transaction=True)
async def test_a_failing_context_exit_still_frees_the_slot():
    thread_id = await amake_job_session()

    @asynccontextmanager
    async def _context(**_kwargs):
        yield disk_ctx()
        raise OSError("clone cleanup failed")

    with agent_stack(_agent(), context=_context), pytest.raises(OSError, match="clone cleanup failed"):
        await execute_run(make_spec(thread_id=thread_id, lock=Wait(holder_id="run-1", timeout_s=1)))

    assert await active_holder(thread_id) is None


async def test_an_agent_configuration_error_reaches_on_failure_before_any_agent_is_built():
    error = AgentConfigurationError("no default model configured")
    on_failure = AsyncMock()

    with agent_stack(_agent(), resolve=MagicMock(side_effect=error)) as stack, pytest.raises(AgentConfigurationError):
        await execute_run(make_spec(), RunHooks(on_failure=on_failure))

    stack.create_agent.assert_not_awaited()
    on_failure.assert_awaited_once_with(error, draft_published=False, snapshot=None)


async def test_an_agent_that_returns_no_messages_fails_the_run():
    agent = _agent(messages=[])
    on_failure = AsyncMock()

    with agent_stack(agent), pytest.raises(ValueError, match="no messages"):
        await execute_run(make_spec(), RunHooks(on_failure=on_failure))

    agent.aget_state.assert_not_awaited()
    on_failure.assert_awaited_once()


def _unrecorded():
    """Stub the run-row writes a spec naming ``run-1``, which has no row, would make."""
    return (
        patch("sessions.executor.run._persist_resolved_agent", new=AsyncMock()),
        patch("sessions.executor.run._record_measurements", new=AsyncMock()),
        patch("sessions.executor.run._record_publish_result", new=AsyncMock()),
    )


async def test_the_ref_sync_and_the_claim_run_when_asked():
    spec = make_spec(persist_ref=True, arm_watch=True, run_id="run-1", acting_user_id=7, sandbox_env_id="env-1")
    persist, measure, record = _unrecorded()

    with agent_stack(_agent(state={"merge_request": MR, "published": True})) as stack, persist, measure, record:
        await execute_run(spec)

    stack.persist.assert_awaited_once_with(
        thread_id=spec.thread_id, current_ref="main", merge_request=MR, published=True
    )
    assert stack.claimed == [{"run_id": "run-1", "merge_request": MR, "pushed_sha": "", "repo_id": None}]


async def test_the_claim_carries_the_sha_the_run_pushed():
    payload = publish_result_payload(status="pushed", pushed_sha="e96f1f77")
    agent = _agent(state={"merge_request": MR, "published": True})

    async def _ainvoke(_input, *, config, **_kwargs):
        await RunnableLambda(_dispatch_publish_result).ainvoke(payload, config=config)
        return {"messages": [MagicMock(content="done")]}

    agent.ainvoke = AsyncMock(side_effect=_ainvoke)
    persist, measure, record = _unrecorded()
    with agent_stack(agent) as stack, persist, measure, record:
        await execute_run(make_spec(arm_watch=True, run_id="run-1"))

    assert stack.claimed == [{"run_id": "run-1", "merge_request": MR, "pushed_sha": "e96f1f77", "repo_id": None}]


def _sibling_state(*repo_ids: str, published: bool = True, created: bool = False) -> list[dict]:
    from automation.agent.git_state import RepoPublish
    from codebase.base import MergeRequest, User

    return [
        RepoPublish(
            repo_id=repo_id,
            merge_request=MergeRequest(
                repo_id=repo_id,
                merge_request_id=index,
                source_branch=f"daiv/{index}",
                target_branch="main",
                title="t",
                description="d",
                web_url=f"https://git/{repo_id}/-/merge_requests/{index}",
                author=User(id=1, username="bot"),
            ),
            published=published,
            current_ref=f"daiv/{index}",
            pushed_sha=f"sha{index}" if published else "",
            created_merge_request=created,
        ).to_state()
        for index, repo_id in enumerate(repo_ids, start=1)
    ]


async def test_after_run_keeps_each_sibling_publish_and_claims_each_published_merge_request():
    spec = make_spec(persist_ref=True, arm_watch=True, run_id="run-1")
    state = {"merge_request": MR, "published": True, "repo_publishes": _sibling_state("g/mod", "g/lib")}

    with (
        agent_stack(_agent(state=state)) as stack,
        patch("sessions.executor.run._persist_resolved_agent", new=AsyncMock()),
        patch("sessions.executor.run._record_measurements", new=AsyncMock()),
    ):
        await execute_run(spec)

    assert [(claim["repo_id"], claim["pushed_sha"]) for claim in stack.claimed] == [
        (None, ""),
        ("g/mod", "sha1"),
        ("g/lib", "sha2"),
    ]
    assert [claim["merge_request"].merge_request_id for claim in stack.claimed[1:]] == [1, 2]
    persisted = stack.persist_extra.await_args.args
    assert persisted[0] == spec.thread_id
    assert [rp.repo_id for rp in persisted[1]] == ["g/mod", "g/lib"]


@pytest.mark.parametrize(("published", "arm_watch"), [(False, True), (True, False)], ids=["unpublished", "watch-off"])
async def test_after_run_claims_no_sibling_merge_request_unless_published_with_the_watch(published, arm_watch):
    state = {"published": published, "repo_publishes": _sibling_state("g/mod", published=published)}

    with (
        agent_stack(_agent(state=state)) as stack,
        patch("sessions.executor.run._persist_resolved_agent", new=AsyncMock()),
        patch("sessions.executor.run._record_measurements", new=AsyncMock()),
    ):
        await execute_run(make_spec(persist_ref=True, arm_watch=arm_watch, run_id="run-1"))

    assert stack.claimed == []
    assert [rp.repo_id for rp in stack.persist_extra.await_args.args[1]] == ["g/mod"]


async def test_after_run_ignores_an_unreadable_sibling_publish():
    spec = make_spec(persist_ref=True, arm_watch=True)
    state = {"published": True, "repo_publishes": [{"oops": 1}, *_sibling_state("g/mod")]}

    with (
        agent_stack(_agent(state=state)) as stack,
        patch("sessions.executor.run._persist_resolved_agent", new=AsyncMock()),
        patch("sessions.executor.run._record_measurements", new=AsyncMock()),
    ):
        await execute_run(spec)

    assert [rp.repo_id for rp in stack.persist_extra.await_args.args[1]] == ["g/mod"]


async def test_after_run_skips_persist_without_snapshot():
    agent = _agent()
    agent.aget_state = AsyncMock(side_effect=RedisError("down"))

    with (
        agent_stack(agent) as stack,
        patch("sessions.executor.run._persist_resolved_agent", new=AsyncMock()),
        patch("sessions.executor.run._record_measurements", new=AsyncMock()),
    ):
        await execute_run(make_spec(persist_ref=True))

    stack.persist.assert_not_awaited()
    stack.persist_extra.assert_not_awaited()


@pytest.mark.parametrize(("persist_ref", "arm_watch"), [(True, False), (False, True), (False, False)])
async def test_the_ref_sync_and_the_claim_each_run_only_when_asked(persist_ref, arm_watch):
    persist, measure, record = _unrecorded()
    with agent_stack(_agent(state={"merge_request": MR, "published": True})) as stack, persist, measure, record:
        await execute_run(make_spec(persist_ref=persist_ref, arm_watch=arm_watch, run_id="run-1"))

    assert stack.persist.await_count == int(persist_ref)
    assert len(stack.claimed) == int(arm_watch)


@pytest.mark.parametrize(
    ("state", "run_id"),
    [({"merge_request": MR, "published": False}, "run-1"), ({"merge_request": MR, "published": True}, None)],
    ids=["nothing-published", "no-run"],
)
async def test_nothing_is_claimed_without_a_publish_or_a_run(state, run_id):
    persist, measure, record = _unrecorded()
    with agent_stack(_agent(state=state)) as stack, persist, measure, record:
        await execute_run(make_spec(arm_watch=True, run_id=run_id))

    assert stack.claimed == []


async def test_a_failed_claim_is_logged_and_the_run_still_succeeds(caplog):
    persist, measure, record = _unrecorded()
    with (
        agent_stack(_agent(state={"merge_request": MR, "published": True})),
        persist,
        measure,
        record,
        patch.object(Ownerships, "aclaim", new=AsyncMock(side_effect=RuntimeError("db down"))),
        caplog.at_level("ERROR", logger="daiv.sessions"),
    ):
        outcome = await execute_run(make_spec(arm_watch=True, run_id="run-1"))

    assert outcome.response_text == "done"
    assert "failed to claim the merge request" in caplog.text


async def test_a_claimed_merge_request_has_its_ci_judged_at_once():
    ownership = SimpleNamespace(repo_id="owner/repo", source_branch="daiv/fix")
    persist, measure, record = _unrecorded()
    with (
        agent_stack(_agent(state={"merge_request": MR, "published": True})),
        persist,
        measure,
        record,
        patch.object(Ownerships, "aclaim", new=AsyncMock(return_value=ownership)),
        patch("sessions.tasks.evaluate_pipeline_watch_task") as evaluate,
    ):
        evaluate.aenqueue = AsyncMock()
        await execute_run(make_spec(arm_watch=True, run_id="run-1"))

    evaluate.aenqueue.assert_awaited_once_with(repo_id="owner/repo", ref="daiv/fix")


async def _job_run(**fields) -> tuple[Session, Run]:
    session = await Session.objects.aget(thread_id=await amake_job_session(**fields))
    run = await Run.objects.acreate(
        session=session, trigger_type=SessionOrigin.API_JOB, status=RunStatus.RUNNING, repo_id="owner/repo"
    )
    return session, run


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("error", [None, RuntimeError("agent blew up")], ids=["succeeds", "fails"])
async def test_a_run_records_the_model_it_resolved(error):
    session, run = await _job_run()
    agent = _agent()
    agent.ainvoke.side_effect = error

    with agent_stack(agent), pytest.raises(RuntimeError, match="agent blew up") if error else nullcontext():
        await execute_run(make_spec(thread_id=session.thread_id, run_id=str(run.pk)))

    await run.arefresh_from_db()
    assert (run.agent_model, run.agent_thinking_level) == ("claude-4-7-opus", "medium")


RESOLVED = "openrouter:anthropic/claude-opus-5-5"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("stored", "spec", "pinned"),
    [
        ({"origin": SessionOrigin.CHAT}, {}, (RESOLVED, "medium")),
        ({"origin": SessionOrigin.UI_JOB}, {}, (RESOLVED, "medium")),
        ({"origin": SessionOrigin.SCHEDULE}, {}, (RESOLVED, "medium")),
        ({"origin": SessionOrigin.API_JOB}, {}, ("", "")),
        ({"origin": SessionOrigin.ISSUE_WEBHOOK}, {}, ("", "")),
        ({"origin": SessionOrigin.CHAT}, {"use_max": True}, ("", "")),
        ({"origin": SessionOrigin.CHAT}, {"agent_model": RESOLVED}, ("", "")),
        (
            {"origin": SessionOrigin.CHAT, "agent_thinking_level": "high"},
            {"agent_thinking_level": "high"},
            (RESOLVED, "high"),
        ),
        ({"origin": SessionOrigin.CHAT, "agent_model": RESOLVED}, {"agent_model": RESOLVED}, (RESOLVED, "medium")),
        (
            {"origin": SessionOrigin.CHAT, "agent_model": "claude-earlier", "agent_thinking_level": "low"},
            {"agent_model": RESOLVED},
            ("claude-earlier", "low"),
        ),
    ],
    ids=[
        "a-chat",
        "a-hand-off",
        "a-scheduled-run",
        "an-api-job",
        "a-webhook",
        "max-mode",
        "a-run-with-its-own-model",
        "a-picked-level-stays",
        "a-picked-model-takes-the-level",
        "what-is-pinned-stays",
    ],
)
async def test_the_first_run_pins_what_the_person_left_to_the_default(model_providers, stored, spec, pinned):
    session, run = await _job_run(**stored)
    resolve = MagicMock(return_value=resolved_to(RESOLVED, thinking_level="medium"))

    with agent_stack(_agent(), resolve=resolve):
        await execute_run(make_spec(thread_id=session.thread_id, run_id=str(run.pk), **spec))

    await session.arefresh_from_db()
    assert (session.agent_model, session.agent_thinking_level) == pinned


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("origin", "told"), [(SessionOrigin.CHAT, True), (SessionOrigin.API_JOB, False)])
async def test_open_pages_hear_of_a_pinned_model(model_providers, origin, told):
    session, run = await _job_run(origin=origin)
    resolve = MagicMock(return_value=resolved_to(RESOLVED, thinking_level="medium"))

    with agent_stack(_agent(), resolve=resolve), patch("sessions.executor.run.asession_changed") as changed:
        await execute_run(make_spec(thread_id=session.thread_id, run_id=str(run.pk)))

    assert changed.await_args_list == ([call(session.thread_id)] if told else [])


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("model", ["off:model-x", "nokey:model-x"], ids=["provider-off", "no-api-key"])
async def test_a_model_no_run_can_use_is_not_pinned(model_providers, model):
    session, run = await _job_run(origin=SessionOrigin.CHAT)
    resolve = MagicMock(return_value=resolved_to(model, thinking_level="medium"))

    with agent_stack(_agent(), resolve=resolve):
        await execute_run(make_spec(thread_id=session.thread_id, run_id=str(run.pk)))

    await session.arefresh_from_db()
    assert (session.agent_model, session.agent_thinking_level) == ("", "")


def _tagged(kind: str = "out_of_credits", provider: str = "openrouter") -> RuntimeError:
    error = RuntimeError("provider said no")
    tag_provider_failure(error, ProviderFailure(kind, provider))
    return error


@pytest.mark.django_db(transaction=True)
async def test_a_provider_failure_is_recorded_on_the_run():
    session, run = await _job_run()
    agent = _agent()
    agent.ainvoke.side_effect = _tagged()

    with agent_stack(agent), pytest.raises(RuntimeError, match="provider said no"):
        await execute_run(make_spec(thread_id=session.thread_id, run_id=str(run.pk)))

    await run.arefresh_from_db()
    assert (run.failure_kind, run.failure_provider) == ("out_of_credits", "openrouter")
    assert run.provider_failure_message() == failure_message("out_of_credits", "openrouter")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("streamed", [False, True])
async def test_a_message_no_hook_could_check_is_recorded_and_recovers_no_draft(streamed):
    session, run = await _job_run()
    agent = _agent()
    agent.ainvoke.side_effect = PromptHooksNeverStartedError()
    spec = make_spec(thread_id=session.thread_id, run_id=str(run.pk), recover_draft=True)

    with (
        agent_stack(agent),
        patch("sessions.executor.run.recover_draft", AsyncMock()) as recover,
        pytest.raises(PromptHooksNeverStartedError),
    ):
        await (_drain(spec, _stream(error=PromptHooksNeverStartedError())) if streamed else execute_run(spec))

    recover.assert_not_awaited()
    await run.arefresh_from_db()
    assert (run.error_message, run.failure_kind) == (PROMPT_HOOKS_NEVER_STARTED_MESSAGE, "")


@pytest.mark.django_db(transaction=True)
async def test_an_untagged_failure_leaves_the_run_fields_blank():
    session, run = await _job_run()
    agent = _agent()
    agent.ainvoke.side_effect = RuntimeError("boom")

    with agent_stack(agent), pytest.raises(RuntimeError, match="boom"):
        await execute_run(make_spec(thread_id=session.thread_id, run_id=str(run.pk)))

    await run.arefresh_from_db()
    assert (run.failure_kind, run.failure_provider) == ("", "")
    assert run.provider_failure_message() is None


@pytest.mark.django_db(transaction=True)
async def test_stream_run_records_a_provider_failure_found_through_the_cause_chain():
    session, run = await _job_run()
    wrapper = RuntimeError("run failed")
    wrapper.__cause__ = _tagged("rate_limited", "anthropic")

    with agent_stack(_agent()), pytest.raises(RuntimeError, match="run failed"):
        await _drain(make_spec(thread_id=session.thread_id, run_id=str(run.pk)), _stream(error=wrapper))

    await run.arefresh_from_db()
    assert (run.failure_kind, run.failure_provider) == ("rate_limited", "anthropic")


@pytest.mark.django_db(transaction=True)
async def test_a_failing_record_does_not_replace_the_runs_error():
    session, run = await _job_run()
    agent = _agent()
    agent.ainvoke.side_effect = _tagged()

    with (
        agent_stack(agent),
        patch.object(Run.objects, "filter", side_effect=RuntimeError("db down")),
        pytest.raises(RuntimeError, match="provider said no"),
    ):
        await execute_run(make_spec(thread_id=session.thread_id, run_id=str(run.pk)))


@pytest.mark.django_db(transaction=True)
async def test_a_run_whose_agent_raises_keeps_the_spend_of_the_calls_it_made():
    session, run = await _job_run()
    usage = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
    model = GenericFakeChatModel(
        messages=iter([
            AIMessage(content="a", usage_metadata=usage, response_metadata={"model_name": "claude-sonnet-4-6"}),
            AIMessage(content="b", usage_metadata=usage, response_metadata={"model_name": "claude-sonnet-4-6"}),
        ]),
        metadata={"daiv_provider_slug": "anthropic", "daiv_provider_name": "Anthropic"},
    )

    async def _invoke(*_args, **_kwargs):
        await model.ainvoke("first")
        await model.ainvoke("second")
        raise RuntimeError("agent blew up")

    agent = _agent()
    agent.ainvoke = AsyncMock(side_effect=_invoke)
    with agent_stack(agent), pytest.raises(RuntimeError, match="agent blew up"):
        await execute_run(make_spec(thread_id=session.thread_id, run_id=str(run.pk)))

    await run.arefresh_from_db()
    record = await SpendRecord.objects.aget(run=run)
    assert (record.provider_slug, record.input_tokens, record.total_tokens) == ("anthropic", 200, 220)
    assert run.total_tokens == 220


@pytest.mark.django_db(transaction=True)
async def test_the_agent_runs_with_the_specs_run_bound_for_artifacts():
    session, run = await _job_run()
    agent = _agent()
    resolved = []

    async def _invoke(*_args, **_kwargs):
        resolved.append(await aresolve_active_run(session.thread_id))
        return {"messages": [MagicMock(content="done")]}

    agent.ainvoke = AsyncMock(side_effect=_invoke)
    with agent_stack(agent):
        await execute_run(make_spec(thread_id=session.thread_id, run_id=str(run.pk)))

    assert resolved == [run]
    assert await aresolve_active_run(session.thread_id) is None


async def test_every_agent_it_builds_stores_artifacts_on_the_run():
    """Chat, jobs, webhooks, schedules and evals all build their agent here; without the store the tools array loses
    ``publish_artifact``."""
    with agent_stack(_agent()) as stack:
        await execute_run(make_spec())

    assert isinstance(stack.create_agent.await_args.kwargs["artifact_store"], RunArtifactStore)


@pytest.mark.django_db(transaction=True)
async def test_a_spec_without_a_run_leaves_the_session_model_alone():
    thread_id = await amake_job_session()

    with agent_stack(_agent()):
        await execute_run(make_spec(thread_id=thread_id))

    assert (await Session.objects.aget(thread_id=thread_id)).agent_model == ""


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("error", [None, RuntimeError("agent blew up")], ids=["succeeds", "fails"])
async def test_a_db_error_while_writing_the_run_row_is_swallowed(caplog, error):
    session, run = await _job_run()
    agent = _agent()
    agent.ainvoke.side_effect = error

    with (
        agent_stack(agent),
        patch.object(Run.objects, "filter", side_effect=RuntimeError("db connection failed")),
        caplog.at_level("ERROR", logger="daiv.sessions"),
        pytest.raises(RuntimeError, match="agent blew up") if error else nullcontext(),
    ):
        await execute_run(make_spec(thread_id=session.thread_id, run_id=str(run.pk)))

    assert "failed to persist resolved agent model" in caplog.text
    assert "failed to record run measurements" in caplog.text


async def test_a_failing_on_failure_hook_does_not_mask_the_run_error(caplog):
    agent = _agent()
    agent.ainvoke = AsyncMock(side_effect=RuntimeError("agent blew up"))

    with (
        agent_stack(agent),
        caplog.at_level("ERROR", logger="daiv.sessions"),
        pytest.raises(RuntimeError, match="agent blew up"),
    ):
        await execute_run(make_spec(), RunHooks(on_failure=AsyncMock(side_effect=OSError("platform down"))))

    assert "on_failure hook failed" in caplog.text


async def test_a_failing_on_success_hook_propagates_without_calling_on_failure():
    on_failure = AsyncMock()

    with agent_stack(_agent()), pytest.raises(OSError, match="platform down"):
        await execute_run(
            make_spec(), RunHooks(on_success=AsyncMock(side_effect=OSError("platform down")), on_failure=on_failure)
        )

    on_failure.assert_not_awaited()


@pytest.mark.django_db(transaction=True)
async def test_a_lock_that_never_frees_reaches_on_failure():
    """The trigger hears about a run that gave up waiting, so it can tell its user instead of going quiet."""
    thread_id = await amake_job_session(active_run_id="chat-run")
    on_failure = AsyncMock()

    with (
        agent_stack(_agent()) as stack,
        patch("sessions.executor.lock.LOCK_POLL_INTERVAL_S", 0.01),
        pytest.raises(SessionLockTimeoutError, match="not released within"),
    ):
        await execute_run(
            make_spec(thread_id=thread_id, lock=Wait(holder_id="run-1", timeout_s=0.05)),
            RunHooks(on_failure=on_failure),
        )

    [exc] = on_failure.await_args.args
    assert isinstance(exc, SessionLockTimeoutError)
    assert on_failure.await_args.kwargs == {"draft_published": False, "snapshot": None}
    assert stack.events == []
    stack.create_agent.assert_not_awaited()
    assert await active_holder(thread_id) == "chat-run"


@pytest.mark.django_db(transaction=True)
async def test_a_worker_shutdown_stops_a_run_waiting_for_the_slot_and_ends_it_interrupted(worker_shutdown):
    thread_id = await amake_job_session(active_run_id="chat-run")
    run = await Run.objects.acreate(
        session_id=thread_id, trigger_type=SessionOrigin.API_JOB, repo_id="owner/repo", status=RunStatus.RUNNING
    )
    on_failure = AsyncMock()

    async def _shut_down_soon():
        await asyncio.sleep(0.05)
        worker_shutdown.request()

    spec = make_spec(thread_id=thread_id, lock=Wait(holder_id=str(run.pk), timeout_s=5), run_id=str(run.pk))
    with (
        agent_stack(_agent()) as stack,
        patch("sessions.executor.lock.LOCK_POLL_INTERVAL_S", 0.01),
        pytest.raises(WorkerShutdownError),
    ):
        await asyncio.gather(execute_run(spec, RunHooks(on_failure=on_failure)), _shut_down_soon())

    assert isinstance(on_failure.await_args.args[0], WorkerShutdownError)
    stack.create_agent.assert_not_awaited()
    assert await active_holder(thread_id) == "chat-run"
    await run.arefresh_from_db()
    assert (run.status, run.error_message) == (RunStatus.FAILED, INTERRUPTED_MESSAGE)


def _agent_a_worker_shutdown_stops(worker_shutdown) -> AsyncMock:
    agent = _agent()

    async def _invoke(*_args, **_kwargs):
        worker_shutdown.request()
        await asyncio.Event().wait()

    agent.ainvoke = AsyncMock(side_effect=_invoke)
    return agent


async def test_a_worker_shutdown_stops_a_run_that_has_no_stop_check_of_its_own(worker_shutdown):
    agent = _agent_a_worker_shutdown_stops(worker_shutdown)

    with (
        agent_stack(agent),
        patch("sessions.executor.run.STOP_POLL_INTERVAL_S", 0.01),
        pytest.raises(WorkerShutdownError),
    ):
        await execute_run(make_spec())


@pytest.mark.django_db(transaction=True)
async def test_run_finished_sees_what_on_failure_wrote_to_a_run_a_worker_shutdown_stopped(
    worker_shutdown, run_finished_spy
):
    session, run = await _job_run()
    agent = _agent_a_worker_shutdown_stops(worker_shutdown)

    async def _on_failure(exc, *, draft_published, snapshot):
        await Run.objects.filter(pk=run.pk).aupdate(classify_eligible=False)

    spec = make_spec(thread_id=session.thread_id, lock=Wait(holder_id=str(run.pk), timeout_s=1), run_id=str(run.pk))

    with (
        agent_stack(agent),
        patch("sessions.executor.run.STOP_POLL_INTERVAL_S", 0.01),
        pytest.raises(WorkerShutdownError),
    ):
        await execute_run(spec, RunHooks(on_failure=_on_failure))

    finished = run_finished_spy.call_args.kwargs["run"]
    assert (finished.error_message, finished.classify_eligible) == (INTERRUPTED_MESSAGE, False)


@pytest.mark.django_db(transaction=True)
async def test_a_run_its_should_stop_stopped_is_not_interrupted_by_a_worker_shutdown_that_follows(worker_shutdown):
    session, run = await _job_run()

    async def _on_failure(exc, *, draft_published, snapshot):
        worker_shutdown.request()

    spec = make_spec(thread_id=session.thread_id, lock=Wait(holder_id=str(run.pk), timeout_s=1), run_id=str(run.pk))

    with agent_stack(_agent()), pytest.raises(RunStoppedError) as stopped:
        await execute_run(spec, RunHooks(on_failure=_on_failure), should_stop=AsyncMock(return_value=True))

    assert not isinstance(stopped.value, WorkerShutdownError)
    await run.arefresh_from_db()
    assert run.status == RunStatus.RUNNING


@pytest.mark.django_db(transaction=True)
async def test_a_non_timeout_lock_error_reaches_on_failure_without_entering_the_context():
    thread_id = await amake_job_session()
    on_failure = AsyncMock()

    with (
        agent_stack(_agent()) as stack,
        patch("sessions.executor.lock.SessionLock.try_claim", AsyncMock(side_effect=RuntimeError("db down"))),
        pytest.raises(RuntimeError, match="db down"),
    ):
        await execute_run(
            make_spec(thread_id=thread_id, lock=Wait(holder_id="run-1", timeout_s=1)), RunHooks(on_failure=on_failure)
        )

    [exc] = on_failure.await_args.args
    assert isinstance(exc, RuntimeError)
    assert on_failure.await_args.kwargs == {"draft_published": False, "snapshot": None}
    assert stack.events == []
    stack.create_agent.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [
        RedisError("connection refused"),
        OSError("network unreachable"),
        json.JSONDecodeError("bad", "<doc>", 0),
        RedisSearchError("Error while searching: connection refused"),
    ],
    ids=["redis", "os", "json", "redis-search"],
)
async def test_a_failed_checkpoint_read_still_finishes_the_run(error, caplog):
    """The agent already finished, so the hook and the watch still run, without a checkpoint. The ref sync is skipped:
    an unread checkpoint can't tell it what published."""
    agent = _agent()
    agent.aget_state = AsyncMock(side_effect=error)
    on_success = AsyncMock()

    with agent_stack(agent) as stack, caplog.at_level("WARNING", logger="daiv.sessions"):
        outcome = await execute_run(make_spec(persist_ref=True, arm_watch=True), RunHooks(on_success=on_success))

    assert outcome.snapshot is None
    on_success.assert_awaited_once_with(outcome)
    stack.persist.assert_not_awaited()
    assert stack.claimed == []
    assert stack.build_result.call_args.kwargs["snapshot"] is None
    [record] = caplog.records
    assert (record.levelname, record.exc_info[1]) == ("ERROR", error)
    assert "ref sync and the merge request claim" in record.getMessage()


async def test_a_checkpoint_read_that_fails_for_another_reason_fails_the_run():
    """Only transport and serialization errors degrade; a programming error still surfaces."""
    agent = _agent()
    agent.aget_state = AsyncMock(side_effect=KeyError("checkpoint key missing"))
    on_failure = AsyncMock()

    with agent_stack(agent), pytest.raises(KeyError):
        await execute_run(make_spec(), RunHooks(on_failure=on_failure))

    on_failure.assert_awaited_once()


@pytest.mark.parametrize(
    ("clone_ref", "head_detached", "expected"), [("master", False, "master"), ("v1.0", True, "")], ids=["branch", "tag"]
)
async def test_the_ref_sync_compares_against_the_branch_the_clone_landed_on(clone_ref, head_detached, expected):
    spec = make_spec(ref=None, persist_ref=True)

    with agent_stack(_agent(state={"merge_request": MR})) as stack:
        stack.ctx.repo.ref, stack.ctx.repo.head_detached = clone_ref, head_detached
        await execute_run(spec)

    stack.persist.assert_awaited_once_with(
        thread_id=spec.thread_id, current_ref=expected, merge_request=MR, published=False
    )


async def test_it_hands_the_webhook_context_to_the_clone():
    issue, merge_request = MagicMock(), MagicMock()

    with agent_stack(_agent()) as stack:
        await execute_run(make_spec(issue=issue, merge_request=merge_request, fallback_ref_on_missing=True))

    assert stack.context_kwargs["issue"] is issue
    assert stack.context_kwargs["merge_request"] is merge_request
    assert stack.context_kwargs["fallback_ref_on_missing"] is True


@pytest.mark.parametrize(("use_max", "extra"), [(True, {"use_max": True}), (False, {})], ids=["max", "default"])
async def test_use_max_reaches_model_resolution_only_when_set(use_max, extra):
    with agent_stack(_agent()) as stack:
        await execute_run(make_spec(use_max=use_max))

    assert stack.resolve.call_args.kwargs == {
        "site": stack.site,
        "repo": stack.ctx.config,
        "run": RunOverrides(**extra),
    }


@pytest.mark.parametrize("thinking_level", ["high", None], ids=["high", "no-thinking"])
async def test_an_exact_model_chain_replaces_model_resolution(thinking_level):
    """The chain and its thinking level run as given: nothing is appended, and ``None`` isn't the site default."""
    spec = make_spec(model_names=("model-a", "model-b"), agent_thinking_level=thinking_level)

    with agent_stack(_agent(), resolve=resolve_agent_settings) as stack:
        await execute_run(spec)

    agent = stack.create_agent.await_args.kwargs["settings"].agent
    assert (agent.names, agent.thinking_level) == (("model-a", "model-b"), thinking_level)
    assert stack.langsmith.call_args.kwargs["model"] == "model-a"


async def test_it_hands_the_extra_options_to_the_clone_and_the_agent():
    repo_client = MagicMock()
    spec = make_spec(
        context_options={"offline": True, "repo_client": repo_client}, agent_options={"capture_patch": True}
    )

    with agent_stack(_agent()) as stack:
        await execute_run(spec)

    assert (stack.context_kwargs["offline"], stack.context_kwargs["repo_client"]) == (True, repo_client)
    stack.create_agent.assert_awaited_once_with(
        settings=stack.resolve.return_value,
        ctx=stack.ctx,
        checkpointer=stack.checkpointer,
        ask_user_enabled=True,
        workspace=ANY,
        artifact_store=ANY,
        tool_media_store=ANY,
        mcp_tools=[],
        session_links=_session_links(spec.thread_id),
        is_merged=ANY,
        delegator=ANY,
        capture_patch=True,
    )


async def test_a_one_shot_run_has_no_session_links():
    with agent_stack(_agent()) as stack:
        await execute_run(make_spec(thread_id=None))

    assert stack.create_agent.await_args.kwargs["session_links"] is None


@pytest.mark.parametrize(
    ("spec_overrides", "orchestration", "delegates"),
    [({}, True, True), ({"thread_id": None}, True, False), ({}, False, False)],
    ids=["session-run", "one-shot-run", "repo-off"],
)
async def test_a_session_run_on_a_repo_with_orchestration_gets_its_sessions_delegator(
    spec_overrides, orchestration, delegates
):
    spec = make_spec(**spec_overrides)
    settings = agent_settings(
        repo=RepositoryConfig(orchestration={"enabled": orchestration}),
        run=RunOverrides(model_names=("claude-4-7-opus",)),
    )

    with agent_stack(_agent(), resolve=MagicMock(return_value=settings)) as stack:
        await execute_run(spec)

    delegator = stack.create_agent.await_args.kwargs["delegator"]
    assert (delegator is stack.delegator_for.return_value) is delegates
    if delegates:
        stack.delegator_for.assert_awaited_once_with(spec.thread_id)


async def test_the_agent_gets_its_sessions_links_when_the_settings_keep_them_off_the_git_platform():
    """The agent may still link to its session from elsewhere; the publisher applies the switch."""
    settings = agent_settings(repo=RepositoryConfig(session_link=False))
    spec = make_spec()

    with agent_stack(_agent(), resolve=MagicMock(return_value=settings)) as stack:
        await execute_run(spec)

    assert stack.create_agent.await_args.kwargs["session_links"] == _session_links(spec.thread_id)


async def test_session_links_that_cannot_be_built_leave_the_run_without_them(caplog):
    """A link is cosmetic: a missing Sites row costs the run its links, not its work."""
    with agent_stack(_agent()) as stack, caplog.at_level("WARNING", logger="daiv.sessions"):
        stack.build_absolute_url.side_effect = Site.DoesNotExist("no site")
        await execute_run(make_spec())

    assert stack.create_agent.await_args.kwargs["session_links"] is None
    assert "could not build the session links" in caplog.text


async def test_the_web_toggles_reach_the_resolver():
    spec = make_spec(web_search_enabled=False, web_fetch_enabled=True)

    with agent_stack(_agent()) as stack:
        await execute_run(spec)

    run = stack.resolve.call_args.kwargs["run"]
    assert (run.web_search_enabled, run.web_fetch_enabled) == (False, True)


async def test_a_run_that_ended_on_a_question_reports_it():
    messages = [HumanMessage(content="migrate"), *ask_user_question_messages()]
    agent = _agent(messages=messages, state={"messages": messages})

    with agent_stack(agent):
        outcome = await execute_run(make_spec())

    assert outcome.response_text == render_questions(SAMPLE_QUESTION_PAYLOAD)
    assert outcome.agent_result["question"] == SAMPLE_QUESTION_PAYLOAD


async def test_a_run_without_a_question_reports_none():
    agent = _agent(state={"messages": [HumanMessage(content="migrate"), AIMessage(content="done")]})

    with agent_stack(agent):
        outcome = await execute_run(make_spec())

    assert outcome.agent_result["question"] is None


async def test_a_failed_snapshot_read_reports_no_question():
    agent = _agent()
    agent.aget_state = AsyncMock(side_effect=RedisError("connection refused"))

    with agent_stack(agent):
        outcome = await execute_run(make_spec())

    assert outcome.agent_result["question"] is None
    assert outcome.snapshot is None


@pytest.mark.parametrize(
    "spec_kwargs",
    [
        pytest.param({"thread_id": "t-1", "ask_user_enabled": False}, id="disabled"),
        pytest.param({"thread_id": None, "ask_user_enabled": True, "lock": NoLock()}, id="one-shot"),
    ],
)
async def test_the_agent_does_not_ask_when_nobody_can_answer(spec_kwargs):
    with agent_stack(_agent()) as stack:
        await execute_run(make_spec(**spec_kwargs))

    assert stack.create_agent.await_args.kwargs["ask_user_enabled"] is False


class TestRefFallback:
    """The clone degraded off a vanished branch (its MR merged and deleted): the session is re-pinned to where it
    landed, so the next turn doesn't ask for a branch that is gone. Moved from ``address_issue_task``'s tests."""

    @staticmethod
    async def _run(
        *, ref: str | None, cloned_ref: str, fallback: bool = True, reset_error: Exception | None = None
    ) -> SimpleNamespace:
        agent = _agent()
        spec = make_spec(ref=ref, fallback_ref_on_missing=fallback)
        with agent_stack(agent) as stack:
            stack.ctx.repo.ref = cloned_ref
            stack.reset.side_effect = reset_error
            await execute_run(spec)
        return SimpleNamespace(reset=stack.reset, spec=spec, agent=agent)

    async def test_a_vanished_branch_re_pins_the_session(self):
        run = await self._run(ref="fix/10", cloned_ref="master")

        run.reset.assert_awaited_once_with(thread_id=run.spec.thread_id, new_ref="master")

    async def test_a_clone_that_landed_on_the_asked_ref_leaves_the_session_alone(self):
        run = await self._run(ref="fix/10", cloned_ref="fix/10")

        run.reset.assert_not_awaited()

    async def test_a_first_turn_never_pins_the_default_branch_onto_the_session(self):
        """A first turn asks for no ref, so the default branch it lands on is not a working branch."""
        run = await self._run(ref=None, cloned_ref="master")

        run.reset.assert_not_awaited()

    async def test_a_spec_without_fallback_never_re_pins(self):
        run = await self._run(ref="fix/10", cloned_ref="master", fallback=False)

        run.reset.assert_not_awaited()

    async def test_a_failed_re_pin_still_runs_the_turn(self, caplog):
        """The fallback clone already succeeded, so a failed write to a cosmetic pointer must not abort the run."""
        with caplog.at_level("ERROR", logger="daiv.sessions"):
            run = await self._run(ref="fix/10", cloned_ref="master", reset_error=RuntimeError("db down"))

        run.reset.assert_awaited_once()
        run.agent.ainvoke.assert_awaited_once()
        assert "failed to reset session ref" in caplog.text


async def test_an_agent_error_recovers_a_draft_inside_the_context_and_tells_on_failure():
    agent = _agent(state={"merge_request": None})
    agent.ainvoke = AsyncMock(side_effect=RuntimeError("agent blew up"))
    on_failure = AsyncMock()
    spec = make_spec(recover_draft=True)
    recovered_state = MagicMock(values={"merge_request": MR})

    with agent_stack(agent) as stack:

        async def _recover(*_args, **_kwargs):
            stack.events.append("draft recovered")
            agent.aget_state.return_value = recovered_state
            return _recovery_outcome(created=False)

        with (
            patch("sessions.executor.run.recover_draft", new=AsyncMock(side_effect=_recover)) as recover,
            pytest.raises(RuntimeError, match="agent blew up"),
        ):
            await execute_run(spec, RunHooks(on_failure=on_failure))

    recover.assert_awaited_once_with(
        stack.ctx,
        agent,
        stack.langsmith.return_value,
        thread_id=spec.thread_id,
        workspace=stack.create_agent.await_args.kwargs["workspace"],
        settings=stack.resolve.return_value,
        session_links=stack.create_agent.await_args.kwargs["session_links"],
        on_publish=ANY,
    )
    assert stack.events == ["context entered", "draft recovered", "context exited"]
    agent.aget_state.assert_awaited_once_with(config=stack.langsmith.return_value)
    on_failure.assert_awaited_once_with(agent.ainvoke.side_effect, draft_published=True, snapshot=recovered_state)


async def test_a_recovered_sibling_draft_is_kept_on_its_row():
    agent = _agent(state={"merge_request": None})
    agent.ainvoke = AsyncMock(side_effect=RuntimeError("agent blew up"))

    with agent_stack(agent) as stack:

        async def _recover(*_args, **_kwargs):
            agent.aget_state.return_value = MagicMock(values={"repo_publishes": _sibling_state("g/mod")})

        with (
            patch("sessions.executor.run.recover_draft", new=AsyncMock(side_effect=_recover)),
            pytest.raises(RuntimeError, match="agent blew up"),
        ):
            await execute_run(make_spec(recover_draft=True, persist_ref=True, arm_watch=True, run_id="run-1"))

    assert [rp.repo_id for rp in stack.persist_extra.await_args.args[1]] == ["g/mod"]
    assert stack.claimed == []


def _sibling_payloads(*repo_ids: str, created: bool = False) -> list[dict]:
    from automation.agent.git_state import RepoPublish

    return [repo_publish_payload(RepoPublish.from_state(state)) for state in _sibling_state(*repo_ids, created=created)]


async def test_a_recovered_sibling_draft_is_recorded_as_opened_on_the_run():
    agent = _agent(state={"merge_request": None})
    agent.ainvoke = AsyncMock(side_effect=RuntimeError("agent blew up"))
    rows = MagicMock(aupdate=AsyncMock())

    async def _recover(*_args, on_publish, **_kwargs):
        for payload in _sibling_payloads("g/mod", created=True):
            on_publish(payload)

    with (
        agent_stack(agent),
        patch("sessions.executor.run.recover_draft", new=AsyncMock(side_effect=_recover)),
        patch("sessions.executor.run.Run.objects.filter", return_value=rows),
        pytest.raises(RuntimeError, match="agent blew up"),
    ):
        await execute_run(make_spec(recover_draft=True, run_id="run-1"))

    (kwargs,) = [c.kwargs for c in rows.aupdate.await_args_list if "repo_publishes" in c.kwargs]
    assert [(p["repository"], p["status"]) for p in kwargs["repo_publishes"]] == [("g/mod", "opened")]


async def test_a_run_that_failed_before_publishing_records_no_sibling_publish_left_in_the_checkpoint():
    agent = _agent(state={"repo_publishes": _sibling_state("g/mod")})
    agent.ainvoke = AsyncMock(side_effect=RuntimeError("sandbox never started"))
    rows = MagicMock(aupdate=AsyncMock())

    with (
        agent_stack(agent),
        patch("sessions.executor.run.recover_draft", new=AsyncMock(return_value=None)),
        patch("sessions.executor.run.Run.objects.filter", return_value=rows),
        pytest.raises(RuntimeError, match="sandbox never started"),
    ):
        await execute_run(make_spec(recover_draft=True, run_id="run-1"))

    assert not [c for c in rows.aupdate.await_args_list if {"repo_publishes", "sibling_pushed_shas"} & c.kwargs.keys()]


def _recovery_outcome(*, created: bool) -> PublishOutcome:
    return PublishOutcome(
        merge_request=make_merge_request(merge_request_id=11, web_url="https://git.example/mr/11"),
        published=True,
        created_merge_request=created,
        diff_stats=MergeRequestDiffStats(lines_added=5, lines_removed=2, files_changed=3),
    )


async def _dispatch_publish_result(payload: dict) -> None:
    await adispatch_custom_event(PUBLISH_RESULT_EVENT, payload)


async def _publish_writes(
    payload: dict | None,
    *,
    error: type[BaseException] | None = RuntimeError,
    via_stream: bool = False,
    update: AsyncMock | None = None,
    recovered: PublishOutcome | None = None,
    siblings: list[dict] | None = None,
) -> list[tuple[str, dict]]:
    """Run after a runnable invoked under the run's config dispatched ``payload`` and then ``siblings``, then raise
    ``error`` (``None``: the run succeeds); return the run's publish writes as ``(pk, fields)``. ``recovered`` is what
    draft recovery opens."""

    async def _publish(config) -> None:
        for dispatched in [payload, *(siblings or [])]:
            if dispatched is not None:
                await RunnableLambda(_dispatch_publish_result).ainvoke(dispatched, config=config)

    async def _ainvoke(_input, *, config, **_kwargs):
        await _publish(config)
        if error is not None:
            raise error("agent blew up")
        return {"messages": [MagicMock(content="done")]}

    async def _events(run):
        await _publish(run.config)
        if error is not None:
            raise error("agent blew up")
        yield "done"

    agent = _agent()
    agent.ainvoke = AsyncMock(side_effect=_ainvoke)
    update = update or AsyncMock()
    writes = []

    def _filter(**lookup):
        async def _aupdate(**fields):
            await update(**fields)
            if PUBLISH_KEYS & fields.keys():
                writes.append((lookup.get("pk"), fields))

        return SimpleNamespace(aupdate=_aupdate)

    spec = make_spec(run_id="run-1", recover_draft=recovered is not None)
    with (
        agent_stack(agent),
        patch("sessions.executor.run.Run.objects") as objects,
        patch("sessions.executor.run.recover_draft", new=AsyncMock(return_value=recovered)),
        pytest.raises(error) if error is not None else nullcontext(),
    ):
        objects.filter.side_effect = _filter
        if via_stream:
            await _drain(spec, _events)
        else:
            await execute_run(spec)
    return writes


PUBLISH_KEYS = {"publish_status", "merge_request_iid", "lines_added"}
OPENED = publish_result_payload(
    status="opened",
    merge_request=make_merge_request(merge_request_id=7, web_url="https://git.example/mr/7"),
    diff_stats=MergeRequestDiffStats(lines_added=4, lines_removed=1, files_changed=2),
)
OPENED_FIELDS = {
    "merge_request_iid": 7,
    "merge_request_web_url": "https://git.example/mr/7",
    "merge_request_title": "Test MR",
    "publish_status": "opened",
    "files_changed": 2,
    "lines_added": 4,
    "lines_removed": 1,
}
DRAFT_FIELDS = {
    "merge_request_iid": 11,
    "merge_request_web_url": "https://git.example/mr/11",
    "merge_request_title": "Test MR",
    "files_changed": 3,
    "lines_added": 5,
    "lines_removed": 2,
    "code_changes": True,
}


@pytest.mark.parametrize("via_stream", [False, True], ids=["execute_run", "stream_run"])
async def test_a_run_that_failed_after_publishing_keeps_its_publish_result(via_stream):
    assert await _publish_writes(OPENED, via_stream=via_stream) == [("run-1", OPENED_FIELDS)]


async def test_a_run_that_succeeds_records_its_publish_result():
    assert await _publish_writes(OPENED, error=None) == [("run-1", OPENED_FIELDS)]


async def test_the_publish_result_records_the_sha_the_run_pushed():
    pushed = publish_result_payload(status="pushed", pushed_sha="e96f1f77")

    [(_pk, fields)] = await _publish_writes(pushed, error=None)

    assert fields["pushed_sha"] == "e96f1f77"


async def test_a_cancelled_run_keeps_the_result_it_already_published():
    assert await _publish_writes(OPENED, error=asyncio.CancelledError) == [("run-1", OPENED_FIELDS)]


@pytest.mark.parametrize("via_stream", [False, True], ids=["execute_run", "stream_run"])
async def test_a_failed_publish_records_its_kind(via_stream):
    writes = await _publish_writes(
        publish_result_payload(status="failed", error_kind="push_rejected"), via_stream=via_stream
    )

    assert writes == [("run-1", {"publish_status": "failed", "publish_error": "push_rejected"})]


async def test_the_run_records_each_extra_repositorys_result_and_pushed_commit_in_one_write():
    siblings = _sibling_payloads("g/mod", "g/lib")

    writes = await _publish_writes(OPENED, error=None, siblings=siblings)

    assert writes == [("run-1", {**OPENED_FIELDS, "repo_publishes": siblings, "sibling_pushed_shas": ["sha1", "sha2"]})]


async def test_a_failed_publish_result_write_is_logged_and_the_run_error_still_propagates(caplog):
    with caplog.at_level("ERROR", logger="daiv.sessions"):
        await _publish_writes(publish_result_payload(status="pushed"), update=AsyncMock(side_effect=OSError("db")))

    assert "failed to record the publish result" in caplog.text


async def test_a_draft_recovery_opened_is_recorded_on_the_run():
    writes = await _publish_writes(None, recovered=_recovery_outcome(created=True))

    assert writes == [("run-1", {**DRAFT_FIELDS, "publish_status": "opened"})]


@pytest.mark.parametrize("outcome", [_recovery_outcome(created=False), None], ids=["existing-mr", "nothing-landed"])
async def test_a_recovery_that_opened_no_draft_records_nothing_on_the_run(outcome):
    assert await _publish_writes(None, recovered=outcome) == []


async def test_a_recovered_draft_replaces_the_pushed_branch_it_opened_the_merge_request_for():
    pushed = publish_result_payload(
        status="pushed", error_kind="mr_pending", diff_stats=MergeRequestDiffStats(files_changed=1, lines_added=1)
    )

    writes = await _publish_writes(pushed, recovered=_recovery_outcome(created=True))

    assert writes == [("run-1", {**DRAFT_FIELDS, "publish_status": "opened"})]


async def test_a_draft_recovered_after_a_failed_publish_keeps_the_failure_beside_it():
    failed = publish_result_payload(status="failed", error_kind="mr_failed")

    writes = await _publish_writes(failed, recovered=_recovery_outcome(created=True))

    assert writes == [("run-1", {**DRAFT_FIELDS, "publish_status": "failed", "publish_error": "mr_failed"})]


@pytest.mark.django_db(transaction=True)
async def test_the_recovered_draft_lands_on_the_run_row():
    thread_id = await amake_job_session()
    run = await Run.objects.acreate(
        session_id=thread_id, trigger_type=SessionOrigin.UI_JOB, repo_id="owner/repo", status=RunStatus.RUNNING
    )
    await _record_publish_result(str(run.pk), None, _recovery_outcome(created=True), repo_id="owner/repo")

    await run.arefresh_from_db()
    assert (run.merge_request_iid, run.merge_request_web_url, run.code_changes, run.publish_status) == (
        11,
        "https://git.example/mr/11",
        True,
        "opened",
    )
    assert (run.files_changed, run.lines_added, run.lines_removed) == (3, 5, 2)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("status", "sibling_status", "created", "tracked"),
    [
        ("opened", "pushed", False, {"owner/repo", "g/lib"}),
        ("not_published", "opened", False, {"g/lib"}),
        ("failed", "failed", False, set()),
        ("failed", "not_published", True, {"owner/repo"}),
    ],
)
async def test_the_merge_history_tracks_each_repository_a_run_published_in(status, sibling_status, created, tracked):
    run = await Run.objects.acreate(
        session_id=await amake_job_session(), trigger_type=SessionOrigin.UI_JOB, repo_id="owner/repo"
    )

    for _ in range(2):
        await _record_publish_result(
            str(run.pk),
            publish_result_payload(status=status),
            _recovery_outcome(created=created),
            siblings=[publish_result_payload(status=sibling_status, repository="g/lib")],
            repo_id="owner/repo",
        )

    assert {repo_id async for repo_id in MergeHistorySync.objects.values_list("repo_id", flat=True)} == tracked


@pytest.mark.django_db(transaction=True)
async def test_a_history_that_cannot_be_tracked_does_not_fail_the_run(caplog):
    run = await Run.objects.acreate(
        session_id=await amake_job_session(), trigger_type=SessionOrigin.UI_JOB, repo_id="owner/repo"
    )
    with patch.object(MergeHistorySync.objects, "track", side_effect=RuntimeError("db down")):
        await _record_publish_result(
            str(run.pk), publish_result_payload(status="opened"), None, siblings=[], repo_id="owner/repo"
        )

    assert "failed to track the merge history of owner/repo" in caplog.text


async def test_a_setup_error_skips_draft_recovery():
    error = AgentConfigurationError("no default model configured")
    on_failure = AsyncMock()

    with (
        agent_stack(_agent(), resolve=MagicMock(side_effect=error)),
        patch("sessions.executor.run.recover_draft", new=AsyncMock()) as recover,
        pytest.raises(AgentConfigurationError),
    ):
        await execute_run(make_spec(recover_draft=True), RunHooks(on_failure=on_failure))

    recover.assert_not_awaited()
    on_failure.assert_awaited_once_with(error, draft_published=False, snapshot=None)


async def test_a_post_recovery_snapshot_read_that_fails_does_not_replace_the_agents_error(caplog):
    agent = _agent()
    agent.ainvoke = AsyncMock(side_effect=RuntimeError("agent blew up"))
    agent.aget_state = AsyncMock(side_effect=KeyError("checkpoint key missing"))
    on_failure = AsyncMock()
    spec = make_spec(recover_draft=True)

    with (
        agent_stack(agent),
        patch("sessions.executor.run.recover_draft", new=AsyncMock(return_value=_recovery_outcome(created=False))),
        caplog.at_level("WARNING", logger="daiv.sessions"),
        pytest.raises(RuntimeError, match="agent blew up"),
    ):
        await execute_run(spec, RunHooks(on_failure=on_failure))

    on_failure.assert_awaited_once_with(agent.ainvoke.side_effect, draft_published=True, snapshot=None)
    assert "failed to read agent state" in caplog.text


@pytest.mark.parametrize("loads_review", [True, False])
async def test_the_started_signal_says_whether_the_run_can_review(loads_review):
    with agent_stack(_agent()) as stack, patch("sessions.executor.run.run_started") as started:
        started.asend_robust = AsyncMock()
        stack.ctx.skills = MagicMock(loads_review=loads_review)
        await execute_run(make_spec(run_id="run-1"))

    started.asend_robust.assert_awaited_once_with(sender=Run, run_id="run-1", loads_review=loads_review)


async def test_on_context_ready_sees_the_landed_ref_after_the_re_pin_and_before_the_model_is_resolved():
    order: list[str] = []

    async def _ready(ref):
        order.append(f"ready on {ref}")

    with agent_stack(_agent()) as stack:
        stack.ctx.repo.ref = "master"
        stack.reset.side_effect = lambda **_kwargs: order.append("re-pinned")
        settings = stack.resolve.return_value
        stack.resolve.side_effect = lambda **_kwargs: order.append("resolved") or settings
        await execute_run(make_spec(ref="fix/10", fallback_ref_on_missing=True), RunHooks(on_context_ready=_ready))

    assert order == ["re-pinned", "ready on master", "resolved"]


async def test_a_failing_on_context_ready_fails_the_run_before_any_agent_is_built():
    error = RuntimeError("db down")
    on_failure = AsyncMock()

    with agent_stack(_agent()) as stack, pytest.raises(RuntimeError, match="db down"):
        await execute_run(make_spec(), RunHooks(on_context_ready=AsyncMock(side_effect=error), on_failure=on_failure))

    stack.create_agent.assert_not_awaited()
    on_failure.assert_awaited_once_with(error, draft_published=False, snapshot=None)


async def test_a_run_is_announced_started_once_its_on_context_ready_passed():
    order: list = []

    async def _ready(_ref):
        order.append("ready")

    started = AsyncMock(side_effect=lambda run_id: order.append(("started", run_id)))
    with agent_stack(_agent()), patch("sessions.review_entries.ReviewEntries.astart", started):
        await execute_run(make_spec(run_id="run-1"), RunHooks(on_context_ready=_ready))

    assert order == ["ready", ("started", "run-1")]


async def test_a_run_whose_on_context_ready_failed_is_never_announced_started():
    hooks = RunHooks(on_context_ready=AsyncMock(side_effect=RuntimeError("stopped")))

    with (
        agent_stack(_agent()),
        patch("sessions.review_entries.ReviewEntries.astart", AsyncMock()) as started,
        pytest.raises(RuntimeError, match="stopped"),
    ):
        await execute_run(make_spec(run_id="run-1"), hooks)

    started.assert_not_awaited()


async def test_an_unknown_environment_id_fails_the_run_before_the_clone():
    error = LookupError("Sandbox environment 'env-1' not found")
    on_failure = AsyncMock()

    with agent_stack(_agent()) as stack, pytest.raises(LookupError):
        stack.build_spec.side_effect = error
        await execute_run(make_spec(sandbox_env_id="env-1"), RunHooks(on_failure=on_failure))

    assert stack.events == []
    stack.create_agent.assert_not_awaited()
    on_failure.assert_awaited_once_with(error, draft_published=False, snapshot=None)


async def test_the_agent_is_built_with_the_lfs_a_fresh_containers_seed_downloaded():
    client = FakeSandboxClient.opened()
    ctx = sandbox_ctx(client)
    downloaded = sandbox_ctx(client)
    ctx.adownload_deferred_lfs = AsyncMock(return_value=downloaded)

    with agent_stack(_agent(), ctx=ctx) as stack:
        await execute_run(make_spec())

    assert stack.create_agent.await_args.kwargs["ctx"] is downloaded


async def test_a_run_that_fetched_the_warm_containers_submodules_reuses_it():
    client = FakeSandboxClient.opened()
    session_id = client.add_running_session("sess-1")
    ctx = sandbox_ctx(client)
    ctx.fetched_submodules = ("g/app:libs/core=g/core",)
    earlier = SandboxSession(client, ctx.sandbox, fetched_submodules=ctx.fetched_submodules).fingerprint

    with agent_stack(_agent(), ctx=ctx, checkpointed={"session_id": session_id, "sandbox_fingerprint": earlier}):
        await execute_run(make_spec())

    assert client.calls_to("close_session") == [(session_id, False)]


@pytest.mark.parametrize(
    ("checkpointed", "defer"),
    [
        pytest.param({"session_id": "sess-1"}, True, id="names-a-container"),
        pytest.param({}, False, id="names-none"),
        pytest.param(None, False, id="first-turn"),
    ],
)
async def test_a_sandbox_run_defers_its_clone_only_when_its_checkpoint_names_a_container(checkpointed, defer):
    """Only a container the thread last held can be reused warm; any other run seeds one from the clone."""
    client = FakeSandboxClient.opened()
    client.add_running_session("sess-1")

    with agent_stack(_agent(), ctx=sandbox_ctx(client), checkpointed=checkpointed) as stack:
        await execute_run(make_spec())

    assert stack.context_kwargs["defer_clone"] is defer


@pytest.mark.parametrize(
    ("one_shot", "force"), [pytest.param(False, False, id="session"), pytest.param(True, True, id="one-shot")]
)
async def test_a_finished_run_releases_its_sandbox_session_before_the_context_closes(one_shot, force):
    """The container is stopped for the session's next turn, or removed for a one-shot run (evals, whose graph still
    has a thread), after the after-run steps and while the run's client is still open."""
    client = FakeSandboxClient.opened()
    session_id = client.add_running_session("sess-1")

    with agent_stack(_agent(), ctx=sandbox_ctx(client), checkpointed={"session_id": session_id}) as stack:
        close_session = client.close_session

        async def _recorded_close(sid, *, force=False):
            stack.events.append(f"closed {sid} force={force}")
            await close_session(sid, force=force)

        client.close_session = _recorded_close
        await execute_run(make_spec(thread_id=None) if one_shot else make_spec())

    assert stack.events == ["context entered", "result built", f"closed sess-1 force={force}", "context exited"]


@pytest.mark.parametrize(
    ("one_shot", "force"), [pytest.param(False, False, id="session"), pytest.param(True, True, id="one-shot")]
)
async def test_a_raising_agent_still_releases_its_sandbox_session(one_shot, force):
    """B5: an agent error no longer leaves the container running until the sandbox reaper finds it."""
    client = FakeSandboxClient.opened()
    session_id = client.add_running_session("sess-1")
    agent = _agent()
    agent.ainvoke = AsyncMock(side_effect=RuntimeError("agent blew up"))

    with (
        agent_stack(agent, ctx=sandbox_ctx(client), checkpointed={"session_id": session_id}),
        pytest.raises(RuntimeError, match="agent blew up"),
    ):
        await execute_run(make_spec(thread_id=None) if one_shot else make_spec())

    assert client.calls_to("close_session") == [(session_id, force)]


async def test_the_container_is_acquired_before_the_agent_is_built():
    """Building the agent lists the repository's subagents through the workspace, which needs the container."""
    client = FakeSandboxClient.opened()

    acquired_at_build = []

    with agent_stack(_agent(), ctx=sandbox_ctx(client)) as stack:
        agent = stack.create_agent.return_value

        async def _build(**kwargs):
            acquired_at_build.append(kwargs["workspace"].session.is_acquired)
            return agent

        stack.create_agent.side_effect = _build
        await execute_run(make_spec())

    assert acquired_at_build == [True]


@pytest.mark.parametrize("sandbox", [True, False], ids=["sandbox", "disk"])
async def test_the_contexts_plugins_are_placed_before_the_agent_is_built(sandbox, tmp_path, monkeypatch):
    monkeypatch.setattr("core.archives.default_storage", InMemoryStorage())
    plugin = run_plugin(plugin_json(name="demo") | {"skills/hello/SKILL.md": skill("Says hello")})
    disk = disk_ctx(repo=SimpleNamespace(ref="", clone_seconds=0))
    ctx = sandbox_ctx(FakeSandboxClient.opened()) if sandbox else disk
    ctx.plugins = (plugin,)
    ctx.gitrepo.working_dir = str(tmp_path / "repo")
    ctx.extra_repos = ()
    placed_at_build = []

    with agent_stack(_agent(), ctx=ctx) as stack:
        agent = stack.create_agent.return_value

        async def _build(**kwargs):
            placed_at_build.extend(kwargs["workspace"].plugins.placed)
            return agent

        stack.create_agent.side_effect = _build
        await execute_run(make_spec())

    assert placed_at_build == [plugin]


@pytest.mark.parametrize("sandbox", [True, False], ids=["sandbox", "disk"])
async def test_the_runs_skills_are_placed_before_the_agent_is_built(sandbox, tmp_path):
    line = "This line of the skill is well over forty characters long."
    write_skill(tmp_path / "skills", "deploy", line)
    client = FakeSandboxClient.opened()
    ctx = sandbox_ctx(client) if sandbox else disk_ctx(repo=SimpleNamespace(ref="", clone_seconds=0), extra_repos=())
    ctx.skills = folder_catalog(tmp_path / "skills")
    at_build = []

    with agent_stack(_agent(), ctx=ctx) as stack:
        agent = stack.create_agent.return_value

        async def _build(**kwargs):
            workspace = kwargs["workspace"]
            if sandbox:
                skill_md = client.sessions[workspace.session.session_id].skills["deploy/SKILL.md"]
            else:
                [response] = await workspace.backend.adownload_files(["/workspace/skills/deploy/SKILL.md"])
                skill_md = response.content
            at_build.append((line in skill_md.decode(), workspace.skills.text.appears_in(f"description: {line}")))
            return agent

        stack.create_agent.side_effect = _build
        await execute_run(make_spec())

    assert at_build == [(True, True)]


@pytest.mark.parametrize(
    ("content", "repo", "starts"),
    [
        pytest.param("/help", None, 0, id="builtin"),
        pytest.param("/agents", None, 1, id="reads-the-repository"),
        pytest.param("/help", RepositoryConfig(slash_commands={"enabled": False}), 1, id="slash-commands-off"),
    ],
)
async def test_a_slash_command_turn_acquires_a_container_only_when_the_agent_needs_one(content, repo, starts):
    """``SlashCommandMiddleware`` answers a builtin command without the agent loop, so a container would be paid for
    nothing; ``/agents`` lists the subagents building the agent read from the repository."""
    client = FakeSandboxClient.opened()
    resolve = None if repo is None else MagicMock(return_value=agent_settings(repo=repo))

    with agent_stack(_agent(), ctx=sandbox_ctx(client), resolve=resolve):
        await execute_run(make_spec(input_messages=(HumanMessage(content=content),)))

    assert len(client.calls_to("start_session")) == starts


def _browser_client() -> FakeSandboxClient:
    client = FakeSandboxClient.opened()
    client.capabilities = SandboxCapabilities(browser=True)
    return client


async def test_a_run_whose_switch_and_environment_allow_the_browser_is_built_with_one():
    site = site_snapshot(sandbox_browser_enabled=True)

    with agent_stack(_agent(), ctx=sandbox_ctx(_browser_client(), browser=True), site=site) as stack:
        await execute_run(make_spec())

    assert isinstance(stack.create_agent.await_args.kwargs["workspace"].browser, SandboxBrowser)


async def test_a_fresh_install_gives_no_run_a_browser():
    """The site switch is off by default, so an environment with Browser on still gets none."""
    with agent_stack(_agent(), ctx=sandbox_ctx(_browser_client(), browser=True)) as stack:
        await execute_run(make_spec())

    assert stack.create_agent.await_args.kwargs["workspace"].browser is None


async def test_a_turn_that_skips_the_sandbox_gets_no_browser():
    client = _browser_client()
    site = site_snapshot(sandbox_browser_enabled=True)

    with agent_stack(_agent(), ctx=sandbox_ctx(client, browser=True), site=site) as stack:
        await execute_run(make_spec(input_messages=(HumanMessage(content="/help"),)))

    assert stack.create_agent.await_args.kwargs["workspace"].browser is None
    assert client.calls_to("get_capabilities") == []


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "never-recorded"])
async def test_a_new_container_is_kept_only_once_the_checkpoint_names_it(recorded):
    """A container no checkpoint names could never be reused, so stopping it would only leave it to the reaper."""
    client = FakeSandboxClient.opened()
    agent = _agent()

    with agent_stack(agent, ctx=sandbox_ctx(client)) as stack:

        async def _invoke(*_args, **_kwargs):
            if recorded:
                stack.create_agent.await_args.kwargs["workspace"].session.mark_checkpointed()
            return {"messages": [MagicMock(content="done")]}

        agent.ainvoke = AsyncMock(side_effect=_invoke)
        await execute_run(make_spec())

    assert client.calls_to("close_session") == [("sess-1", not recorded)]


async def test_the_sandbox_session_mints_its_egress_credential_from_the_context():
    """The executor hands the session the clone's credential source, so a fresh container's egress carries the run's
    push token."""
    client = FakeSandboxClient.opened()
    credential = GitEgressCredential.for_token(host="gitlab.com", token="tok")  # noqa: S106

    with agent_stack(_agent(), ctx=sandbox_ctx(client, credential_source=AsyncMock(return_value=[credential]))):
        await execute_run(make_spec())

    [(request,)] = client.calls_to("start_session")
    assert request.egress is not None
    assert [secret.value for secret in request.egress.secrets.values()] == [credential.value]


async def test_a_disk_run_works_in_the_clone():
    with agent_stack(_agent()) as stack:
        await execute_run(make_spec())

    workspace = stack.create_agent.await_args.kwargs["workspace"]
    assert isinstance(workspace, DiskWorkspace)
    assert workspace.git._runner == LocalGitRunner(stack.ctx.gitrepo)


async def test_a_sandbox_run_works_in_a_session_over_the_contexts_client():
    client = FakeSandboxClient.opened()
    ctx = sandbox_ctx(client)

    with agent_stack(_agent(), ctx=ctx) as stack:
        await execute_run(make_spec())

    workspace = stack.create_agent.await_args.kwargs["workspace"]
    assert isinstance(workspace, SandboxWorkspace)
    assert (workspace.session.client, workspace.session._spec) == (client, ctx.sandbox)


@pytest.mark.parametrize(
    ("sandbox", "client"),
    [(sandbox_spec(), None), (None, FakeSandboxClient.opened()), (SimpleNamespace(enabled=False), object())],
    ids=["enabled-without-client", "client-without-spec", "disabled-with-client"],
)
async def test_a_sandbox_spec_and_client_that_disagree_fail_the_run(sandbox, client):
    ctx = MagicMock(repo=SimpleNamespace(ref="main"), sandbox=sandbox, sandbox_client=client)

    with agent_stack(_agent(), ctx=ctx) as stack, pytest.raises(ValueError, match="disagree"):
        await execute_run(make_spec())

    stack.create_agent.assert_not_awaited()


async def test_a_failing_sandbox_release_still_closes_the_context(caplog):
    client = FakeSandboxClient.opened()

    with (
        agent_stack(_agent(), ctx=sandbox_ctx(client)) as stack,
        patch(
            "automation.agent.workspace.session.SandboxSession.release",
            AsyncMock(side_effect=RuntimeError("release bug")),
        ),
        caplog.at_level("ERROR", logger="daiv.sessions"),
    ):
        await execute_run(make_spec())

    assert stack.events[-1] == "context exited"
    assert "failed to release the sandbox session" in caplog.text


@pytest.mark.django_db(transaction=True)
async def test_a_disk_run_records_its_clone_time_and_no_sandbox():
    session, run = await _job_run()

    with agent_stack(_agent()):
        await execute_run(make_spec(thread_id=session.thread_id, run_id=str(run.pk)))

    await run.arefresh_from_db()
    assert (run.clone_seconds, run.sandbox_acquisition) == (1.5, "")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("error", [None, RuntimeError("agent blew up")], ids=["succeeds", "fails"])
async def test_a_sandbox_run_records_how_it_got_its_container(error):
    session, run = await _job_run()
    client = FakeSandboxClient.opened()
    agent = _agent()
    if error is not None:
        agent.ainvoke = AsyncMock(side_effect=error)

    with (
        agent_stack(agent, ctx=sandbox_ctx(client)),
        pytest.raises(RuntimeError, match="agent blew up") if error else nullcontext(),
    ):
        await execute_run(make_spec(thread_id=session.thread_id, run_id=str(run.pk)))

    await run.arefresh_from_db()
    assert (run.clone_seconds, run.sandbox_acquisition) == (2.5, "new")


@pytest.mark.django_db(transaction=True)
async def test_a_sandbox_run_that_never_acquires_a_container_is_recorded_as_not_acquired():
    session, run = await _job_run()

    with agent_stack(_agent(), ctx=sandbox_ctx(FakeSandboxClient.opened())):
        await execute_run(
            make_spec(thread_id=session.thread_id, run_id=str(run.pk), input_messages=(HumanMessage(content="/help"),))
        )

    await run.arefresh_from_db()
    assert (run.clone_seconds, run.sandbox_acquisition) == (2.5, "not_acquired")


@pytest.mark.django_db(transaction=True)
async def test_a_release_cancelled_by_a_repeated_stop_still_records_the_measurements():
    session, run = await _job_run()

    with (
        agent_stack(_agent(), ctx=sandbox_ctx(FakeSandboxClient.opened())),
        patch("sessions.executor.run._release_sandbox", AsyncMock(side_effect=asyncio.CancelledError)),
        pytest.raises(asyncio.CancelledError),
    ):
        await execute_run(make_spec(thread_id=session.thread_id, run_id=str(run.pk)))

    await run.arefresh_from_db()
    assert (run.clone_seconds, run.sandbox_acquisition) == (2.5, "new")


@pytest.mark.django_db(transaction=True)
async def test_a_run_row_that_is_gone_is_logged_not_raised(caplog):
    with agent_stack(_agent()), caplog.at_level("ERROR", logger="daiv.sessions"):
        outcome = await execute_run(make_spec(run_id=str(uuid.uuid4())))

    assert outcome.response_text == "done"
    assert "no Run row" in caplog.text


async def test_a_spec_without_a_run_records_no_measurements():
    with agent_stack(_agent()), patch.object(Run.objects, "filter") as runs:
        await execute_run(make_spec())

    runs.assert_not_called()


def _stream(*events, error: Exception | None = None):
    """A ``stream_run`` factory yielding ``events``, then raising ``error``. ``runs`` records the ``AgentRun``s it was
    handed; ``closed`` says whether it was closed before its end."""

    async def _factory(run):
        _factory.runs.append(run)
        try:
            for event in events:
                yield event
        except GeneratorExit:
            _factory.closed = True
            raise
        if error is not None:
            raise error

    _factory.runs = []
    _factory.closed = False
    return _factory


@asynccontextmanager
async def _context_failing_on_close(**_kwargs):
    try:
        yield disk_ctx(repo=SimpleNamespace(ref="main"))
    finally:
        raise OSError("clone cleanup failed")


async def _drain(spec, stream, hooks=None, *, should_stop=None) -> list:
    stop = should_stop or AsyncMock(return_value=False)
    return [event async for event in stream_run(spec, stream, hooks, should_stop=stop)]


class TestStreamRun:
    async def test_a_stream_builds_the_sandbox_spec_once(self):
        agent = _agent(state={"messages": [MagicMock(content="done")]})

        with agent_stack(agent) as stack:
            await _drain(make_spec(input_messages=(), sandbox_env_id="env-1"), _stream("a", "b"))

        stack.build_spec.assert_awaited_once_with("env-1")
        assert stack.context_kwargs["sandbox_spec"] is stack.build_spec.return_value

    async def test_it_yields_the_streams_events_and_finishes_from_the_checkpoint(self):
        agent = _agent(state={"merge_request": MR, "published": True, "messages": [MagicMock(content="done")]})
        stream = _stream("a", "b")
        on_success = AsyncMock()
        should_stop = AsyncMock(return_value=False)
        spec = make_spec(input_messages=(), persist_ref=True, arm_watch=True, run_id="run-1")
        persist, measure, record = _unrecorded()

        with agent_stack(agent) as stack, persist, measure, record:
            events = await _drain(spec, stream, RunHooks(on_success=on_success), should_stop=should_stop)

        assert events == ["a", "b"]
        [run] = stream.runs
        assert (run.ctx, run.agent, run.config) == (stack.ctx, agent, stack.langsmith.return_value)
        assert stack.events == [
            "context entered",
            "ref synced",
            "merge request claimed",
            "result built",
            "context exited",
        ]
        assert stack.claimed[0]["merge_request"] == MR
        [outcome] = on_success.await_args.args
        assert outcome.response_text == "done"
        should_stop.assert_not_awaited()
        agent.ainvoke.assert_not_awaited()

    async def test_a_failing_stream_fails_the_run_without_the_after_run_steps(self):
        error = RuntimeError("agent blew up")
        agent = _agent()
        on_failure = AsyncMock()

        with agent_stack(agent) as stack, pytest.raises(RuntimeError, match="agent blew up"):
            await _drain(
                make_spec(persist_ref=True, arm_watch=True), _stream("a", error=error), RunHooks(on_failure=on_failure)
            )

        on_failure.assert_awaited_once_with(error, draft_published=False, snapshot=None)
        assert stack.events == ["context entered", "context exited"]
        agent.aget_state.assert_not_awaited()
        stack.persist.assert_not_awaited()
        assert stack.claimed == []

    async def test_a_failing_stream_recovers_a_draft_when_asked(self):
        error = RuntimeError("agent blew up")
        agent = _agent(state={"merge_request": MR})
        on_failure = AsyncMock()

        with (
            agent_stack(agent) as stack,
            patch(
                "sessions.executor.run.recover_draft", new=AsyncMock(return_value=_recovery_outcome(created=False))
            ) as recover,
            pytest.raises(RuntimeError, match="agent blew up"),
        ):
            await _drain(make_spec(recover_draft=True), _stream(error=error), RunHooks(on_failure=on_failure))

        recover.assert_awaited_once_with(
            stack.ctx,
            agent,
            stack.langsmith.return_value,
            thread_id=ANY,
            workspace=stack.create_agent.await_args.kwargs["workspace"],
            settings=stack.resolve.return_value,
            session_links=stack.create_agent.await_args.kwargs["session_links"],
            on_publish=ANY,
        )
        on_failure.assert_awaited_once_with(error, draft_published=True, snapshot=agent.aget_state.return_value)

    @pytest.mark.django_db(transaction=True)
    async def test_a_slot_taken_over_mid_stream_stops_and_closes_the_stream(self):
        thread_id = await amake_job_session(active_run_id="chat-run")
        stream = _stream("a", "b")
        should_stop = AsyncMock(return_value=True)
        on_failure = AsyncMock()
        seen: list = []

        with (
            agent_stack(_agent()) as stack,
            patch("sessions.executor.run.STREAM_HEARTBEAT_INTERVAL_S", 0.0),
            patch("sessions.executor.lock.SessionLock.heartbeat", AsyncMock(return_value=False)),
            pytest.raises(SessionLockLostError),
        ):
            spec = make_spec(thread_id=thread_id, lock=Held(holder_id="chat-run"), persist_ref=True)
            async for event in stream_run(spec, stream, RunHooks(on_failure=on_failure), should_stop=should_stop):
                seen.append(event)

        assert seen == ["a"]
        assert stream.closed
        should_stop.assert_not_awaited()
        assert isinstance(on_failure.await_args.args[0], SessionLockLostError)
        stack.persist.assert_not_awaited()
        assert await active_holder(thread_id) == "chat-run"

    async def test_a_stop_request_stops_and_closes_the_stream(self):
        stream = _stream("a", "b")
        seen: list = []

        with (
            agent_stack(_agent()) as stack,
            patch("sessions.executor.run.STREAM_HEARTBEAT_INTERVAL_S", 0.0),
            patch("sessions.executor.lock.SessionLock.heartbeat", AsyncMock(return_value=True)),
            pytest.raises(RunStoppedError),
        ):
            spec = make_spec(lock=Held(holder_id="chat-run"), persist_ref=True)
            async for event in stream_run(spec, stream, should_stop=AsyncMock(return_value=True)):
                seen.append(event)

        assert seen == ["a"]
        assert stream.closed
        stack.persist.assert_not_awaited()

    async def test_a_stream_without_a_slot_never_heartbeats_but_can_still_stop(self):
        heartbeat = AsyncMock()

        with (
            agent_stack(_agent()),
            patch("sessions.executor.run.STREAM_HEARTBEAT_INTERVAL_S", 0.0),
            patch("sessions.executor.lock.SessionLock.heartbeat", heartbeat),
            pytest.raises(RunStoppedError),
        ):
            await _drain(make_spec(lock=NoLock()), _stream("a"), should_stop=AsyncMock(return_value=True))

        heartbeat.assert_not_awaited()

    async def test_a_failed_stream_close_is_logged_not_raised(self, caplog):
        async def _factory(_run):
            try:
                yield "a"
            except GeneratorExit:
                raise RuntimeError("close failed") from None

        with (
            agent_stack(_agent()),
            patch("sessions.executor.run.STREAM_HEARTBEAT_INTERVAL_S", 0.0),
            caplog.at_level("ERROR", logger="daiv.sessions"),
            pytest.raises(RunStoppedError),
        ):
            await _drain(make_spec(lock=NoLock()), _factory, should_stop=AsyncMock(return_value=True))

        assert "failed to close the stream" in caplog.text

    async def test_a_stream_supervises_its_slot_without_the_background_heartbeat(self):
        loops: list[tuple] = []

        async def _loop(*args):
            loops.append(args)

        async def _suspending(_run):
            await asyncio.sleep(0)
            yield "a"

        with agent_stack(_agent()), patch("sessions.executor.lock._heartbeat_loop", _loop):
            await _drain(make_spec(lock=Held(holder_id="chat-run")), _suspending)

        assert loops == []

    async def test_a_silent_stream_keeps_its_slot_alive(self):
        beats = asyncio.Semaphore(0)

        async def _heartbeat(*_args):
            beats.release()
            return True

        async def _silent(_run):
            for _ in range(3):
                await beats.acquire()
            yield "a"

        with (
            agent_stack(_agent()),
            patch("sessions.executor.run.STOP_POLL_INTERVAL_S", 0.01),
            patch("sessions.executor.lock.SessionLock.heartbeat", _heartbeat),
        ):
            async with asyncio.timeout(5):
                assert await _drain(make_spec(lock=Held(holder_id="chat-run")), _silent) == ["a"]

    @pytest.mark.parametrize(
        ("held", "raised"), [(True, RunStoppedError), (False, SessionLockLostError)], ids=["stop", "slot lost"]
    )
    async def test_a_silent_stream_is_stopped_and_closed(self, held, raised):
        ended: list[str] = []

        async def _silent(_run):
            yield "a"
            try:
                await asyncio.Event().wait()
            finally:
                ended.append("closed")

        with (
            agent_stack(_agent()),
            patch("sessions.executor.run.STOP_POLL_INTERVAL_S", 0.01),
            patch("sessions.executor.lock.SessionLock.heartbeat", AsyncMock(return_value=held)),
            pytest.raises(raised),
        ):
            async with asyncio.timeout(5):
                await _drain(
                    make_spec(lock=Held(holder_id="chat-run")), _silent, should_stop=AsyncMock(return_value=True)
                )

        assert ended == ["closed"]

    async def test_a_silent_stream_that_fails_to_close_still_ends_as_stopped(self, caplog):
        async def _silent(_run):
            try:
                await asyncio.Event().wait()
            finally:
                raise RuntimeError("close failed")
            yield

        with (
            agent_stack(_agent()),
            patch("sessions.executor.run.STOP_POLL_INTERVAL_S", 0.01),
            caplog.at_level("ERROR", logger="daiv.sessions"),
            pytest.raises(RunStoppedError),
        ):
            async with asyncio.timeout(5):
                await _drain(make_spec(lock=NoLock()), _silent, should_stop=AsyncMock(return_value=True))

        assert "failed to close the stream" in caplog.text

    async def test_a_failed_check_leaves_a_silent_stream_running(self, caplog):
        checked = asyncio.Event()

        async def _should_stop():
            checked.set()
            raise RedisError("refused")

        async def _silent(_run):
            await checked.wait()
            await asyncio.sleep(0.05)
            yield "a"

        with (
            agent_stack(_agent()),
            patch("sessions.executor.run.STOP_POLL_INTERVAL_S", 0.01),
            caplog.at_level("ERROR", logger="daiv.sessions"),
        ):
            async with asyncio.timeout(5):
                assert await _drain(make_spec(lock=NoLock()), _silent, should_stop=_should_stop) == ["a"]

        assert "could not check on the silent stream" in caplog.text

    async def test_a_cancelled_silent_stream_ends_as_cancelled(self):
        waiting = asyncio.Event()

        async def _silent(_run):
            waiting.set()
            await asyncio.Event().wait()
            yield

        with agent_stack(_agent()):
            task = asyncio.create_task(_drain(make_spec(lock=NoLock()), _silent))
            await waiting.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    async def test_a_consumer_that_stops_reading_closes_the_stream_and_the_context(self):
        stream = _stream("a", "b")
        on_success, on_failure = AsyncMock(), AsyncMock()

        with agent_stack(_agent()) as stack:
            events = stream_run(
                make_spec(), stream, RunHooks(on_success=on_success, on_failure=on_failure), should_stop=AsyncMock()
            )
            assert await anext(events) == "a"
            await events.aclose()

        assert stream.closed
        assert stack.events == ["context entered", "context exited"]
        on_success.assert_not_awaited()
        on_failure.assert_not_awaited()

    async def test_a_context_that_fails_to_close_under_an_early_close_is_logged_not_raised(self, caplog):
        on_success, on_failure = AsyncMock(), AsyncMock()

        with agent_stack(_agent(), context=_context_failing_on_close), caplog.at_level("ERROR", logger="daiv.sessions"):
            events = stream_run(
                make_spec(),
                _stream("a", "b"),
                RunHooks(on_success=on_success, on_failure=on_failure),
                should_stop=AsyncMock(),
            )
            assert await anext(events) == "a"
            await events.aclose()

        assert "failed to close the run" in caplog.text
        on_success.assert_not_awaited()
        on_failure.assert_not_awaited()

    async def test_a_cancellation_whose_context_fails_to_close_is_still_a_cancellation(self, caplog):
        started = asyncio.Event()

        async def _hanging(_run):
            started.set()
            await asyncio.Event().wait()
            yield  # pragma: no cover

        on_failure = AsyncMock()

        with agent_stack(_agent(), context=_context_failing_on_close), caplog.at_level("ERROR", logger="daiv.sessions"):
            task = asyncio.create_task(_drain(make_spec(), _hanging, RunHooks(on_failure=on_failure)))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert "failed to close the run" in caplog.text
        on_failure.assert_not_awaited()

    async def test_a_failed_checkpoint_read_still_finishes_the_stream(self):
        agent = _agent()
        agent.aget_state = AsyncMock(side_effect=RedisError("connection refused"))
        on_success = AsyncMock()

        with agent_stack(agent) as stack:
            await _drain(make_spec(persist_ref=True, arm_watch=True), _stream("a"), RunHooks(on_success=on_success))

        [outcome] = on_success.await_args.args
        assert (outcome.snapshot, outcome.response_text) == (None, "")
        stack.persist.assert_not_awaited()
        assert stack.claimed == []

    @pytest.mark.django_db(transaction=True)
    async def test_a_lock_that_never_frees_reaches_on_failure_before_any_event(self):
        thread_id = await amake_job_session(active_run_id="chat-run")
        stream = _stream("a")
        on_failure = AsyncMock()

        with (
            agent_stack(_agent()) as stack,
            patch("sessions.executor.lock.LOCK_POLL_INTERVAL_S", 0.01),
            pytest.raises(SessionLockTimeoutError),
        ):
            spec = make_spec(thread_id=thread_id, lock=Wait(holder_id="run-1", timeout_s=0.05))
            await _drain(spec, stream, RunHooks(on_failure=on_failure))

        assert isinstance(on_failure.await_args.args[0], SessionLockTimeoutError)
        assert stream.runs == []
        assert stack.events == []

    async def test_an_unknown_environment_id_reaches_on_failure_before_any_event(self):
        error = LookupError("Sandbox environment 'env-1' not found")
        stream = _stream("a")
        on_failure = AsyncMock()

        with agent_stack(_agent()) as stack, pytest.raises(LookupError):
            stack.build_spec.side_effect = error
            await _drain(make_spec(sandbox_env_id="env-1"), stream, RunHooks(on_failure=on_failure))

        on_failure.assert_awaited_once_with(error, draft_published=False, snapshot=None)
        assert stream.runs == []
        assert stack.events == []

    @pytest.mark.parametrize("ending", ["stop", "reader gone"])
    async def test_a_stream_that_ends_early_still_releases_its_sandbox_session(self, ending):
        """B5: a chat turn the user stopped, or whose browser went away, stops its container."""
        client = FakeSandboxClient.opened()
        session_id = client.add_running_session("sess-1")

        with (
            agent_stack(_agent(), ctx=sandbox_ctx(client), checkpointed={"session_id": session_id}),
            patch("sessions.executor.run.STREAM_HEARTBEAT_INTERVAL_S", 0.0),
        ):
            events = stream_run(
                make_spec(lock=NoLock()), _stream("a", "b"), should_stop=AsyncMock(return_value=ending == "stop")
            )
            assert await anext(events) == "a"
            if ending == "stop":
                with pytest.raises(RunStoppedError):
                    await anext(events)
            else:
                await events.aclose()

        assert client.calls_to("close_session") == [(session_id, False)]

    async def test_a_cancelled_stream_still_releases_its_sandbox_session(self):
        """B5: cancelling the task that consumes a chat turn's stream stops its container."""
        client = FakeSandboxClient.opened()
        session_id = client.add_running_session("sess-1")
        waiting = asyncio.Event()

        async def _hanging(_run):
            yield "a"
            waiting.set()
            await asyncio.Event().wait()

        with agent_stack(_agent(), ctx=sandbox_ctx(client), checkpointed={"session_id": session_id}):
            task = asyncio.create_task(_drain(make_spec(lock=NoLock()), _hanging))
            await waiting.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert client.calls_to("close_session") == [(session_id, False)]

    @pytest.mark.parametrize(
        ("checkpointed", "closes"),
        [
            pytest.param("sess-1", [], id="reused-by-the-new-holder"),
            pytest.param("sess-2", [("sess-1", False)], id="replaced-by-the-new-holder"),
        ],
    )
    @pytest.mark.django_db(transaction=True)
    async def test_a_slot_taken_over_mid_stream_leaves_the_container_only_to_a_holder_that_reused_it(
        self, checkpointed, closes
    ):
        thread_id = await amake_job_session(active_run_id="chat-run")
        client = FakeSandboxClient.opened()
        session_id = client.add_running_session("sess-1")

        with (
            agent_stack(
                _agent(state={"session_id": checkpointed}),
                ctx=sandbox_ctx(client),
                checkpointed={"session_id": session_id},
            ),
            patch("sessions.executor.run.STREAM_HEARTBEAT_INTERVAL_S", 0.0),
            patch("sessions.executor.lock.SessionLock.heartbeat", AsyncMock(return_value=False)),
            pytest.raises(SessionLockLostError),
        ):
            await _drain(make_spec(thread_id=thread_id, lock=Held(holder_id="chat-run")), _stream("a", "b"))

        assert client.calls_to("close_session") == closes


class TestSessionArchive:
    async def test_a_session_run_archives_its_thread_when_it_ends(self, session_archive):
        spec = make_spec()

        with agent_stack(_agent()) as stack:
            await execute_run(spec)

        session_archive.archive.assert_awaited_once_with(stack.checkpointer, spec.thread_id, reset=False)

    async def test_a_failed_run_still_archives_its_thread(self, session_archive):
        agent = _agent()
        agent.ainvoke.side_effect = RuntimeError("agent blew up")
        spec = make_spec()

        with agent_stack(agent) as stack, pytest.raises(RuntimeError, match="agent blew up"):
            await execute_run(spec)

        session_archive.archive.assert_awaited_once_with(stack.checkpointer, spec.thread_id, reset=False)

    async def test_a_stream_its_reader_left_still_archives_its_thread(self, session_archive):
        spec = make_spec()

        with agent_stack(_agent()) as stack:
            events = stream_run(spec, _stream("a", "b"), should_stop=AsyncMock())
            assert await anext(events) == "a"
            await events.aclose()

        session_archive.archive.assert_awaited_once_with(stack.checkpointer, spec.thread_id, reset=False)

    async def test_a_one_shot_run_neither_restores_nor_archives(self, session_archive):
        with agent_stack(_agent()):
            await execute_run(make_spec(thread_id=None))

        session_archive.restore.assert_not_awaited()
        session_archive.archive.assert_not_awaited()

    @pytest.mark.django_db(transaction=True)
    async def test_a_run_that_lost_its_slot_leaves_archiving_to_the_new_holder(self, session_archive):
        thread_id = await amake_job_session(active_run_id="chat-run")

        with (
            agent_stack(_agent()),
            patch("sessions.executor.run.STREAM_HEARTBEAT_INTERVAL_S", 0.0),
            patch("sessions.executor.lock.SessionLock.heartbeat", AsyncMock(return_value=False)),
            pytest.raises(SessionLockLostError),
        ):
            spec = make_spec(thread_id=thread_id, lock=Held(holder_id="chat-run"))
            async for _event in stream_run(spec, _stream("a", "b"), should_stop=AsyncMock(return_value=True)):
                pass

        session_archive.archive.assert_not_awaited()

    async def test_a_session_run_restores_its_archive_before_the_agent_runs(self, session_archive):
        order: list[str] = []
        agent = _agent()
        reply = {"messages": [MagicMock(content="done")]}
        agent.ainvoke.side_effect = lambda *args, **kwargs: order.append("invoke") or reply
        session_archive.restore.side_effect = lambda *args: order.append("restore") or True

        with agent_stack(agent) as stack:
            await execute_run(make_spec())

        session_archive.restore.assert_awaited_once_with(agent, stack.checkpointer, stack.langsmith.return_value)
        assert order == ["restore", "invoke"]

    async def test_a_clear_archives_as_a_reset_and_restores_nothing(self, session_archive):
        ctx = disk_ctx(repo=SimpleNamespace(ref="main", head_detached=False, clone_seconds=1.5), scope=Scope.ISSUE)
        spec = make_spec(scope=Scope.ISSUE, input_messages=(HumanMessage(content="@daiv /clear"),))

        with agent_stack(_agent(), ctx=ctx) as stack:
            await execute_run(spec)

        session_archive.restore.assert_not_awaited()
        session_archive.archive.assert_awaited_once_with(stack.checkpointer, spec.thread_id, reset=True)

    async def test_a_restore_that_fails_fails_the_run_before_the_agent_runs(self, session_archive):
        agent = _agent()
        session_archive.restore.side_effect = ArchiveRestoreError("unreadable")
        on_failure = AsyncMock()

        with agent_stack(agent), pytest.raises(ArchiveRestoreError):
            await execute_run(make_spec(), RunHooks(on_failure=on_failure))

        agent.ainvoke.assert_not_awaited()
        assert isinstance(on_failure.await_args.args[0], ArchiveRestoreError)

    async def test_a_failed_archive_is_logged_and_the_run_still_succeeds(self, session_archive, caplog):
        session_archive.archive.side_effect = RedisError("down")
        spec = make_spec()

        with agent_stack(_agent()), caplog.at_level("ERROR", logger="daiv.sessions"):
            outcome = await execute_run(spec)

        assert outcome is not None
        assert f"executor: failed to archive thread_id={spec.thread_id}" in caplog.text

    async def test_an_archive_slower_than_its_timeout_is_abandoned(self, session_archive, caplog):
        async def _slow(*args, **kwargs):
            await asyncio.sleep(5)

        session_archive.archive.side_effect = _slow

        with (
            agent_stack(_agent()),
            patch("sessions.executor.run.ARCHIVE_TIMEOUT_S", 0.01),
            caplog.at_level("ERROR", logger="daiv.sessions"),
        ):
            await execute_run(make_spec())

        assert "executor: failed to archive" in caplog.text


class TestFastForward:
    def _workspace(self, acquisition, git=None):
        from automation.agent.workspace.session import SandboxAcquisition

        session = SimpleNamespace(acquisition=getattr(SandboxAcquisition, acquisition))
        return FakeWorkspace(session=session, git=git or Mock(fast_forward=AsyncMock(return_value="advanced")))

    def _ctx(self, *, ref="chore/x", detached=False):
        from codebase.repo_config import Checkout

        config = SimpleNamespace(checkout=Checkout(submodules=True, lfs=True))
        return SimpleNamespace(
            repo=SimpleNamespace(
                repo_id="g/main", ref=ref, current_ref=ref, head_detached=detached, config=config, workspace_path="/w"
            )
        )

    async def test_a_warm_sandbox_is_brought_up_to_the_remote_branch(self):
        from sessions.executor.run import _fast_forward

        from automation.agent.workspace.git_manager import PublishScope

        workspace = self._workspace("WARM")

        assert await _fast_forward(make_spec(), self._ctx(), workspace) == "advanced"
        workspace.git.fast_forward.assert_awaited_once_with("chore/x", scope=PublishScope(submodules=True, lfs=True))

    @pytest.mark.parametrize(
        ("acquisition", "ctx", "thread_id"),
        [("NEW", {}, "t"), ("WARM", {"detached": True}, "t"), ("WARM", {"ref": ""}, "t"), ("WARM", {}, None)],
        ids=["fresh-sandbox", "detached-head", "no-branch", "one-shot"],
    )
    async def test_anything_else_is_left_as_it_is(self, acquisition, ctx, thread_id):
        from sessions.executor.run import _fast_forward

        workspace = self._workspace(acquisition)

        assert await _fast_forward(make_spec(thread_id=thread_id), self._ctx(**ctx), workspace) is None
        workspace.git.fast_forward.assert_not_awaited()

    async def test_a_disk_checkout_is_fresh_already(self):
        from sessions.executor.run import _fast_forward

        workspace = FakeWorkspace()

        assert await _fast_forward(make_spec(), self._ctx(), workspace) is None
        workspace.git.fast_forward.assert_not_awaited()

    async def test_a_failure_is_logged_and_the_run_goes_on(self, caplog):
        from sessions.executor.run import _fast_forward

        workspace = self._workspace("WARM")
        workspace.git.fast_forward.side_effect = RuntimeError("container gone")

        with caplog.at_level("ERROR", logger="daiv.sessions"):
            assert await _fast_forward(make_spec(), self._ctx(), workspace) == "unreachable"

        assert "could not fast-forward the checkout of g/main" in caplog.text

    @pytest.mark.parametrize(
        ("acquisition", "repo_ids", "moves"),
        [("WARM", {"g/mod"}, True), ("WARM", set(), False), ("NEW", {"g/mod"}, False)],
        ids=["left-its-branch", "on-its-branch", "fresh-sandbox"],
    )
    async def test_a_warm_extra_checkout_follows_its_repository_off_a_merged_branch(
        self, tmp_path, acquisition, repo_ids, moves
    ):
        from sessions.executor.run import _move_to_default_branch

        from tests.unit_tests.submodule_repos import World

        world = World(tmp_path)
        world.create("g/mod", {"f": "1\n"})
        world.commit("g/mod", {"f": "fixed\n"}, branch="daiv/mod")
        checkout = world.clone("g/mod", branch="daiv/mod")
        squashed = world.commit("g/mod", {"f": "fixed\n"}, message="squashed")
        handle = SimpleNamespace(
            repo_id="g/mod", current_ref="main", config=RepositoryConfig(), workspace_path="/workspace/repos/g/mod"
        )
        workspace = self._workspace(acquisition, GitManager(LocalGitRunner(checkout)))

        await _move_to_default_branch(make_spec(), SimpleNamespace(extra_repos=(handle,)), workspace, repo_ids)

        assert (checkout.head.commit.hexsha == squashed) is moves

    async def test_only_the_extra_repositories_with_no_branch_are_moved(self):
        rows = [
            SimpleNamespace(repo_id="g/left", ref="", sandbox_environment_id=None),
            SimpleNamespace(repo_id="g/mod", ref="fix-x", sandbox_environment_id=None),
        ]

        with (
            agent_stack(_agent()) as stack,
            patch("sessions.executor.run._move_to_default_branch", new=AsyncMock()) as move,
        ):
            stack.load_extra_repos.return_value = rows
            await execute_run(make_spec())

        assert move.await_args.args[3] == {"g/left"}

    async def test_the_input_is_built_from_what_the_fast_forward_did(self):
        built = HumanMessage(content="built late")
        factory = AsyncMock(return_value=(built,))
        agent = _agent()

        with agent_stack(agent) as stack:
            stack.fast_forward.return_value = "advanced"
            await execute_run(make_spec(input_factory=factory))

        factory.assert_awaited_once_with("advanced")
        assert agent.ainvoke.await_args.args[0] == {"messages": [built]}


class TestBrowserRelease:
    """The run's browser is released before its sandbox session, whatever ended the run."""

    @staticmethod
    def _browser_run(client: FakeSandboxClient | None = None, *, checkpointed=None):
        client = client or _browser_client()
        site = site_snapshot(sandbox_browser_enabled=True)
        return client, agent_stack(
            _agent(), ctx=sandbox_ctx(client, browser=True), site=site, checkpointed=checkpointed
        )

    @staticmethod
    def _record_release(events: list[str], *, error: BaseException | None = None):
        async def _release(browser, *, stop=True):
            events.append(f"browser released stop={stop}")
            if error is not None:
                raise error

        return patch.object(SandboxBrowser, "arelease", autospec=True, side_effect=_release)

    @staticmethod
    def _record_close(client: FakeSandboxClient, events: list[str]) -> None:
        close_session = client.close_session

        async def _recorded_close(sid, *, force=False):
            events.append(f"closed {sid}")
            await close_session(sid, force=force)

        client.close_session = _recorded_close

    async def test_a_finished_run_releases_the_browser_before_the_sandbox(self):
        client, stack_cm = self._browser_run()
        with stack_cm as stack, self._record_release(stack.events):
            self._record_close(client, stack.events)
            await execute_run(make_spec())

        assert stack.events.index("browser released stop=True") < stack.events.index("closed sess-1")

    async def test_a_run_without_a_browser_releases_none(self):
        events: list[str] = []
        with agent_stack(_agent(), ctx=sandbox_ctx(_browser_client())), self._record_release(events):
            await execute_run(make_spec())

        assert events == []

    @pytest.mark.parametrize(
        "error",
        [RuntimeError("agent blew up"), asyncio.CancelledError(), TimeoutError("run timed out")],
        ids=["failure", "cancelled", "timeout"],
    )
    async def test_a_run_that_ends_badly_still_releases_the_browser_and_the_sandbox(self, error):
        client, stack_cm = self._browser_run()
        with stack_cm as stack, self._record_release(stack.events), pytest.raises(type(error)):
            stack.create_agent.return_value.ainvoke = AsyncMock(side_effect=error)
            self._record_close(client, stack.events)
            await execute_run(make_spec())

        assert stack.events.index("browser released stop=True") < stack.events.index("closed sess-1")
        assert client.calls_to("close_session") == [("sess-1", True)]

    @pytest.mark.django_db(transaction=True)
    async def test_a_stopped_run_still_releases_the_browser(self):
        thread_id = await amake_job_session()
        invoked = asyncio.Event()

        async def _invoke(*_args, **_kwargs):
            invoked.set()
            await asyncio.Event().wait()

        async def _should_stop():
            return invoked.is_set()

        client, stack_cm = self._browser_run()
        with (
            stack_cm as stack,
            self._record_release(stack.events),
            patch("sessions.executor.run.STOP_POLL_INTERVAL_S", 0.01),
            pytest.raises(RunStoppedError),
        ):
            stack.create_agent.return_value.ainvoke = AsyncMock(side_effect=_invoke)
            self._record_close(client, stack.events)
            await execute_run(
                make_spec(thread_id=thread_id, lock=Wait(holder_id="run-1", timeout_s=1)), should_stop=_should_stop
            )

        assert stack.events.index("browser released stop=True") < stack.events.index("closed sess-1")

    async def test_a_cancelled_browser_release_still_releases_the_sandbox_after_it(self):
        client, stack_cm = self._browser_run()
        with (
            stack_cm as stack,
            self._record_release(stack.events, error=asyncio.CancelledError()),
            pytest.raises(asyncio.CancelledError),
        ):
            self._record_close(client, stack.events)
            await execute_run(make_spec())

        assert stack.events.index("browser released stop=True") < stack.events.index("closed sess-1")

    async def test_a_failing_browser_release_is_logged_and_the_sandbox_is_still_released(self, caplog):
        client, stack_cm = self._browser_run()
        with (
            stack_cm as stack,
            self._record_release(stack.events, error=RuntimeError("release blew up")),
            caplog.at_level("ERROR", logger="daiv.sessions"),
        ):
            await execute_run(make_spec())

        assert client.calls_to("close_session")
        assert "failed to release the browser" in caplog.text

    @pytest.mark.django_db(transaction=True)
    async def test_a_run_that_lost_its_slot_leaves_the_browser_running_for_the_new_holder(self):
        thread_id = await amake_job_session(active_run_id="chat-run")
        client = _browser_client()
        session_id = client.add_running_session("sess-1")
        site = site_snapshot(sandbox_browser_enabled=True)
        events: list[str] = []

        with (
            agent_stack(
                _agent(state={"session_id": "sess-1"}),
                ctx=sandbox_ctx(client, browser=True),
                site=site,
                checkpointed={"session_id": session_id},
            ),
            self._record_release(events),
            patch("sessions.executor.run.STREAM_HEARTBEAT_INTERVAL_S", 0.0),
            patch("sessions.executor.lock.SessionLock.heartbeat", AsyncMock(return_value=False)),
            pytest.raises(SessionLockLostError),
        ):
            await _drain(make_spec(thread_id=thread_id, lock=Held(holder_id="chat-run")), _stream("a", "b"))

        assert events == ["browser released stop=False"]
        assert client.calls_to("close_session") == []


@pytest.mark.django_db
class TestPersonRepoAccess:
    """Research R4, R14: the checkout reads and publishes as the run's attributed person."""

    @staticmethod
    def _run(**kwargs):
        from tests.unit_tests.sessions.conftest import make_run

        return make_run(session_id=str(uuid.uuid4()), status="RUNNING", **kwargs)

    def test_a_daiv_user_is_checked_by_visibility_and_running(self, member_user):
        run = self._run(user=member_user, acts_as_user=False)
        access = PersonRepoAccess(str(run.pk))

        with (
            patch("codebase.authorization.can_view", return_value=True) as can_view,
            patch("codebase.authorization.can_run", return_value=False) as can_run,
            patch("codebase.authorization.is_catalogued", return_value=True) as catalogued,
        ):
            assert (access.can_read("g/lib"), access.can_write("g/lib"), access.in_catalog("g/lib")) == (
                True,
                False,
                True,
            )

        can_view.assert_called_once_with(member_user, "g/lib")
        can_run.assert_called_once_with(member_user, "g/lib")
        catalogued.assert_called_once_with("g/lib")

    def test_a_platform_account_is_checked_by_its_mirrored_access(self):
        run = self._run(external_provider="gitlab", external_uid="42")
        access = PersonRepoAccess(str(run.pk))

        with (
            patch("codebase.authorization.platform_account_can_view", return_value=True) as can_view,
            patch("codebase.authorization.platform_account_can_write", return_value=True) as can_write,
        ):
            assert access.can_read("g/lib") and access.can_write("g/lib")

        can_view.assert_called_once_with("42", "g/lib")
        can_write.assert_called_once_with("42", "g/lib")

    def test_a_run_daiv_started_on_its_own_uses_its_sessions_platform_account(self):
        from sessions.models import Session, SessionOrigin

        run = self._run(trigger_type=SessionOrigin.PIPELINE_WEBHOOK)
        Session.objects.filter(pk=run.session_id).update(external_provider="gitlab", external_uid="77")
        access = PersonRepoAccess(str(run.pk))

        with patch("codebase.authorization.platform_account_can_view", return_value=True) as can_view:
            assert access.can_read("g/lib")

        can_view.assert_called_once_with("77", "g/lib")
        run.refresh_from_db()
        assert (run.user_id, run.external_uid) == (None, "")

    @pytest.mark.parametrize("run_id", [None, "missing"])
    def test_no_person_answers_no_but_the_catalog_still_answers(self, run_id):
        from sessions.models import Session

        if run_id == "missing":
            run = self._run()
            Session.objects.filter(pk=run.session_id).update(external_provider="gitlab", external_uid="77")
            run_id = str(run.pk)
        access = PersonRepoAccess(run_id)

        with patch("codebase.authorization.is_catalogued", return_value=True):
            assert (access.can_read("g/lib"), access.can_write("g/lib"), access.in_catalog("g/lib")) == (
                False,
                False,
                True,
            )

    def test_the_lookup_happens_once_on_the_first_check(self, django_assert_num_queries, member_user):
        run = self._run(user=member_user)
        access = PersonRepoAccess(str(run.pk))

        with patch("codebase.authorization.can_view", return_value=True), django_assert_num_queries(1):
            access.can_read("a")
            access.can_read("b")


def _submodule_ctx():
    from automation.agent.context import SubmoduleRole

    def sub(path, repo_id, parent=""):
        role = SubmoduleRole(path=path, parent_path=parent, recorded_commit="c" * 40, target_branch="main")
        return SimpleNamespace(repo_id=repo_id, submodule=role, workspace_path=f"/workspace/{repo_id}")

    root = SimpleNamespace(
        repo_id="owner/repo",
        ref="main",
        head_detached=False,
        clone_seconds=0.0,
        workspace_path="/workspace/repo",
        submodules=(sub("libs/lib", "g/lib"), sub("libs/lib/vendor/inner", "g/inner", "libs/lib")),
    )
    return disk_ctx(repo=root, repos=(root,))


class TestSubmodulesInTheRun:
    async def test_fetched_submodules_are_recorded_before_the_agent_runs(self):
        from sessions.multi_repo import FetchedSubmodule

        agent = _agent()
        spec = make_spec()
        recorded_at_invoke = []

        with agent_stack(agent, ctx=_submodule_ctx()) as stack:
            agent.ainvoke.side_effect = lambda *a, **k: (
                recorded_at_invoke.append(stack.record_submodules.await_count)
                or {"messages": [MagicMock(content="ok")]}
            )
            await execute_run(spec)

        assert recorded_at_invoke == [1]
        stack.record_submodules.assert_awaited_once_with(
            spec.thread_id,
            [
                FetchedSubmodule("owner/repo", "owner/repo", "libs/lib", "g/lib"),
                FetchedSubmodule("owner/repo", "g/lib", "libs/lib/vendor/inner", "g/inner"),
            ],
        )

    async def test_the_hints_reach_the_checkout(self):
        hints = SubmoduleHints(
            {"owner/repo": {"libs/lib": "daiv/x"}}, {"owner/repo": {"libs/lib": ("a", "b")}}, frozenset()
        )

        with agent_stack(_agent()) as stack:
            stack.submodule_hints.return_value = hints
            await execute_run(make_spec())

        assert stack.context_kwargs["submodule_branches"] == {"owner/repo": {"libs/lib": "daiv/x"}}
        assert stack.context_kwargs["submodule_pins"] == {"owner/repo": {"libs/lib": ("a", "b")}}

    async def test_a_parent_whose_merge_request_merged_starts_from_its_default_branch(self):
        from automation.agent.context import ExtraRepo

        hints = SubmoduleHints({}, {"owner/repo": {"libs/lib": ("a", "b")}}, frozenset({"owner/repo", "g/mod"}))
        merge_request = MagicMock()

        with agent_stack(_agent()) as stack:
            stack.submodule_hints.return_value = hints
            stack.load_extra_repos.return_value = [
                SimpleNamespace(repo_id="g/mod", ref="daiv/mod", sandbox_environment_id=None)
            ]
            await execute_run(make_spec(ref="daiv/fix", merge_request=merge_request))

        assert (stack.context_kwargs["ref"], stack.context_kwargs["merge_request"]) == (None, None)
        assert stack.context_kwargs["extra_repos"] == [ExtraRepo("g/mod", "")]

    @pytest.mark.parametrize("persist_ref", [True, False])
    async def test_a_submodule_publish_updates_its_row_and_is_claimed_for_the_watch(self, persist_ref):
        sub = RepoPublish(
            repo_id="g/lib",
            merge_request=MergeRequest(
                repo_id="g/lib",
                merge_request_id=3,
                source_branch="daiv/lib",
                target_branch="main",
                title="t",
                description="d",
                author=User(id=1, username="daiv"),
                web_url="u",
            ),
            published=True,
            current_ref="",
            pushed_sha="lib-sha",
            submodule_path="libs/lib",
            root_repo_id="owner/repo",
            parent_repo_id="owner/repo",
        )
        agent = _agent(state={"repo_publishes": [sub.to_state()]})
        spec = make_spec(persist_ref=persist_ref, arm_watch=True, run_id=str(uuid.uuid4()))

        with agent_stack(agent) as stack:
            await execute_run(spec)

        stack.persist_submodules.assert_awaited_once()
        assert stack.persist_submodules.await_args.args == (spec.thread_id, [sub])
        assert ("g/lib", "lib-sha") in [(claim["repo_id"], claim["pushed_sha"]) for claim in stack.claimed]


@pytest.mark.django_db(transaction=True)
class TestSubmoduleHintsLoad:
    async def _session(self, **fields):
        from sessions.models import Session

        return await Session.objects.acreate(thread_id=str(uuid.uuid4()), origin="chat", repo_id="owner/repo", **fields)

    async def test_branches_come_from_the_rows_and_pins_from_the_runs_merge_event(self):
        from sessions.models import EventKind, InboxEvent, Run, SessionSubmodule

        session = await self._session()
        run = await Run.objects.acreate(
            session=session, trigger_type="submodule_merge", repo_id="owner/repo", status="RUNNING", prompt=""
        )
        await SessionSubmodule.objects.acreate(
            session=session,
            root_repo_id="owner/repo",
            parent_repo_id="owner/repo",
            path="libs/lib",
            repo_id="g/lib",
            ref="daiv/lib",
        )
        await SessionSubmodule.objects.acreate(
            session=session, root_repo_id="owner/repo", parent_repo_id="owner/repo", path="libs/ui", repo_id="g/ui"
        )
        await InboxEvent.objects.acreate(
            session=session,
            kind=EventKind.SUBMODULE_MERGED,
            source_key="submodule_merged:g/core!12",
            repo_id="g/core",
            wake=True,
            run=run,
            state="taken",
            payload={
                "path": "libs/core",
                "root_repo_id": "owner/repo",
                "merge_request_iid": 12,
                "recorded_sha": "r",
                "merged_sha": "m",
            },
        )

        with patch.object(SubmoduleHints, "_amerged_parents", AsyncMock(return_value=frozenset())):
            hints = await SubmoduleHints.aload(make_spec(thread_id=session.thread_id, run_id=str(run.pk)), [])

        assert hints.branches == {"owner/repo": {"libs/lib": "daiv/lib"}}
        assert hints.pins == {"owner/repo": {"libs/core": ("r", "m")}}

    async def test_a_merged_parent_is_asked_of_the_platform(self):
        from sessions.models import SessionSubmodule

        session = await self._session(merge_request_iid=5)
        await SessionSubmodule.objects.acreate(
            session=session, root_repo_id="owner/repo", parent_repo_id="owner/repo", path="libs/lib", repo_id="g/lib"
        )
        event = SimpleNamespace(repo_id="g/lib", payload={"root_repo_id": "owner/repo"})
        client = MagicMock()
        client.get_merge_request.return_value = MagicMock(merged=True)
        rows = [row async for row in SessionSubmodule.objects.filter(session=session)]

        with patch("codebase.clients.RepoClient.create_instance", return_value=client):
            merged = await SubmoduleHints._amerged_parents(make_spec(thread_id=session.thread_id), [event], rows, [])

        assert merged == frozenset({"owner/repo"})
        client.get_merge_request.assert_called_once_with("owner/repo", 5)

    async def test_a_chat_sessions_parent_is_the_merge_request_its_latest_run_published(self):
        from sessions.models import Run

        session = await self._session()
        for iid in (6, 7):
            await Run.objects.acreate(
                session=session, trigger_type="chat", repo_id="owner/repo", status="SUCCESSFUL", merge_request_iid=iid
            )
        event = SimpleNamespace(repo_id="g/lib", payload={"root_repo_id": "owner/repo"})
        client = MagicMock()
        client.get_merge_request.return_value = MagicMock(merged=True)

        with patch("codebase.clients.RepoClient.create_instance", return_value=client):
            merged = await SubmoduleHints._amerged_parents(make_spec(thread_id=session.thread_id), [event], [], [])

        assert merged == frozenset({"owner/repo"})
        client.get_merge_request.assert_called_once_with("owner/repo", 7)


@pytest.mark.parametrize(
    ("overrides", "loaded"),
    [
        ({}, ["always"]),
        ({"always": "off"}, []),
        ({"picked": "on"}, ["always", "picked"]),
        ({"always": "off", "picked": "on", "removed": "on"}, ["picked"]),
    ],
)
async def test_a_run_loads_the_plugins_its_switches_leave_on(overrides, loaded):
    always = run_plugin(plugin_json(name="always"))
    picked = dataclasses.replace(run_plugin(plugin_json(name="picked")), is_default=False)

    with agent_stack(_agent()) as stack:
        stack.plugins_for.return_value = (always, picked)
        await execute_run(make_spec(plugin_overrides=overrides))

    assert [plugin.name for plugin in stack.context_kwargs["plugins"]] == loaded
    assert [plugin.name for plugin in stack.build_servers.call_args.args[2]] == loaded
