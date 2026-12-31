from __future__ import annotations

import asyncio
import io
import shutil
import tarfile
import tempfile
import uuid
import weakref
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from asgiref.sync import sync_to_async
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from mcp_connectors.services import RuntimeServers
from plugins.runs import RunPlugin
from sandbox_envs.spec import SandboxSpec
from sessions.executor.lock import NoLock
from sessions.executor.result import parse_agent_result
from sessions.executor.run import SubmoduleHints
from sessions.executor.spec import RunSpec
from sessions.inbox.ownership import Ownerships
from sessions.models import Run
from skills.catalog import SkillCatalog

from automation.agent.agent_settings import RunOverrides
from automation.agent.hooks.runner import HookRunner
from automation.agent.hooks.texts import HookTexts
from automation.agent.mcp.toolkits import McpListing
from automation.agent.middlewares.plugin_hooks import PluginHooksMiddleware
from automation.agent.workspace.session import SessionSeed
from codebase.base import Scope
from core.site_settings import site_settings
from tests.unit_tests.automation.agent.hooks.container import HookContainer, hook_plugin, prompt_hook
from tests.unit_tests.conftest import FakeWorkspace, agent_settings, sandbox_spec, site_snapshot, stub_sandbox_spec
from tests.unit_tests.sessions.conftest import claim_recorder

if TYPE_CHECKING:
    from pathlib import Path

    from langgraph.graph.state import CompiledStateGraph

    from automation.agent.agent_settings import AgentSettings
    from codebase.base import MergeRequest
    from core.site_settings import SiteSnapshot
    from tests.unit_tests.conftest import FakeSandboxClient


def resolved_to(*model_names: str, thinking_level: str | None = None) -> AgentSettings:
    """Settings whose agent runs on ``model_names`` with ``thinking_level``, the rest at the defaults."""
    return agent_settings(run=RunOverrides(model_names=model_names, agent_thinking_level=thinking_level))


def disk_ctx(**attrs) -> MagicMock:
    """A ``RuntimeCtx`` stub with no sandbox, so the executor builds a disk workspace for it, in a temporary folder that
    goes with the stub."""
    root = tempfile.mkdtemp(prefix="daiv-test-")
    gitrepo = MagicMock(working_dir=f"{root}/repo")
    ctx = MagicMock(**{"sandbox": None, "sandbox_client": None, "bot_username": "daiv", "gitrepo": gitrepo, **attrs})
    weakref.finalize(ctx, shutil.rmtree, root, ignore_errors=True)
    return ctx


def stub_repo(**attrs) -> SimpleNamespace:
    """A ``RepoHandle`` stub of a repository this run cloned; ``clone_seconds=None`` is one it did not."""
    fields = {"repo_id": "owner/repo", "ref": "main", "current_ref": "main", "head_detached": False, "submodules": ()}
    return SimpleNamespace(**(fields | {"clone_seconds": 2.5, "workspace_path": "/workspace/repo"} | attrs))


def sandbox_ctx(client: FakeSandboxClient, *, credential_source=None, browser: bool = False, **repo) -> MagicMock:
    """The stubbed clone's ``RuntimeCtx`` for a sandbox run: its spec, its open client and its credential source.
    ``repo`` goes to the main repository's :func:`stub_repo`."""
    main = stub_repo(**repo)
    ctx = MagicMock(
        repo=main,
        repos=(main,),
        extra_repos=(),
        sandbox=sandbox_spec(name="Python", browser=browser),
        sandbox_client=client,
        credential_source=credential_source,
        bot_username="daiv",
        scope=Scope.GLOBAL,
        fetched_submodules=(),
    )
    ctx.adownload_deferred_lfs = AsyncMock(return_value=ctx)
    return ctx


def stub_agent(*, messages: list | None = None, state: dict | None = None) -> AsyncMock:
    agent = AsyncMock()
    agent.get_name = MagicMock(return_value="DAIV Agent")
    agent.ainvoke = AsyncMock(return_value={"messages": [MagicMock(content="done")] if messages is None else messages})
    agent.aget_state = AsyncMock(return_value=MagicMock(values={} if state is None else state))
    return agent


def make_spec(**overrides) -> RunSpec:
    fields = {
        "thread_id": str(uuid.uuid4()),
        "repo_id": "owner/repo",
        "scope": Scope.GLOBAL,
        "input_messages": (HumanMessage(content="hi"),),
        "trigger": "job",
        "lock": NoLock(),
        "ref": "main",
        "agent_model": None,
        "agent_thinking_level": None,
        "use_max": False,
        "sandbox_env_id": None,
        "acting_user_id": None,
        "mcp_overrides": {},
        "plugin_overrides": {},
        "references": (),
        "run_id": None,
    }
    return RunSpec(**(fields | overrides))


def cancelling_invoke(run: Run):
    """An agent invoke that asks ``run`` to stop, then answers only if the stop never comes."""

    async def _invoke(*_args, **_kwargs):
        await sync_to_async(Run.objects.cancel)(run)
        await asyncio.sleep(2)
        return {"messages": [AIMessage(content="done")]}

    return _invoke


def empty_archive() -> bytes:
    buffer = io.BytesIO()
    tarfile.open(fileobj=buffer, mode="w:gz").close()
    return buffer.getvalue()


SITE_URL = "https://daiv.test"


@contextmanager
def _stub_pools():
    """No plugin and no skill for whomever the run acts for."""
    with (
        patch.object(RunPlugin, "for_user", return_value=()) as plugins_for,
        patch.object(SkillCatalog, "for_user", return_value=SkillCatalog()) as skills_for,
    ):
        yield plugins_for, skills_for


@contextmanager
def _stub_live_relay(stack: SimpleNamespace):
    """Stub the run relay ``execute_run`` streams to, recording each live invocation in ``stack.live_calls`` and each
    list of setup steps in ``stack.setups``."""

    async def _ainvoke_live(agent, graph_input, *, config, context, recursion_limit, run_relay):
        stack.live_calls.append(
            SimpleNamespace(run_relay=run_relay, recursion_limit=recursion_limit, graph_input=graph_input)
        )
        return await agent.ainvoke(graph_input, config=config, context=context)

    async def _publish_setup(run_relay, listing):
        stack.setups.append((run_relay.run_id, listing))

    async def _end_stream(run_relay):
        stack.events.append("stream ended")

    with (
        patch("sessions.live.publisher.ainvoke_live", _ainvoke_live),
        patch("sessions.live.publisher.open_stream", AsyncMock(return_value=True)) as open_stream,
        patch("sessions.live.publisher.publish_setup", _publish_setup),
        patch("sessions.live.publisher.end_stream", _end_stream),
        patch("core.redis.RedisConnections.configured", new_callable=PropertyMock, return_value=True) as configured,
        patch(
            "core.redis.redis_connections.build_async_client", return_value=MagicMock(aclose=AsyncMock())
        ) as build_client,
    ):
        yield configured, build_client, open_stream


@contextmanager
def agent_stack(
    agent, *, ctx=None, context=None, resolve=None, site: SiteSnapshot | None = None, checkpointed: dict | None = None
):
    """Stub everything ``execute_run`` builds around ``agent``; the yielded namespace records what it saw.

    ``ctx`` is the ``RuntimeCtx`` the stubbed clone yields (its ``repo.ref`` defaults to ``"main"``), ``context``
    replaces ``set_runtime_ctx`` itself, ``resolve`` replaces ``resolve_agent_settings`` (by default it resolves the
    agent to ``claude-4-7-opus`` at ``medium``), and ``site`` is the snapshot the run takes (the field defaults).
    ``checkpointed`` is the session thread's last checkpoint values (``None``: no checkpoint yet); a fresh container
    is seeded with an empty archive. ``build_spec`` stubs ``build_sandbox_spec``; the spec it returns, ``ctx``'s own
    when it has one, is the one handed to the clone. ``build_servers`` stubs ``build_runtime_servers`` (one server) and
    ``list_tools`` stubs ``list_mcp_tools``: the tools it lists from those servers are the ones handed to the agent.
    ``build_absolute_url`` stubs the session links' URL builder, resolving
    against ``SITE_URL``.
    ``delegator_for`` stubs ``SessionJobDelegator.afor``; the delegator it returns is the one a run that may delegate
    hands over.
    ``plugins_for`` stubs ``RunPlugin.for_user``: nobody has a plugin.
    ``fast_forward`` stubs bringing a warm checkout up to the remote branch; it reports nothing tried.
    """
    last_checkpoint = None if checkpointed is None else SimpleNamespace(checkpoint={"channel_values": checkpointed})
    stack = SimpleNamespace(
        events=[],
        context_kwargs={},
        ctx=ctx
        if ctx is not None
        else disk_ctx(repo=SimpleNamespace(ref="main", head_detached=False, clone_seconds=1.5)),
        checkpointer=SimpleNamespace(aget_tuple=AsyncMock(return_value=last_checkpoint)),
        claimed=[],
        live_calls=[],
        setups=[],
        resolve=resolve or MagicMock(return_value=resolved_to("claude-4-7-opus", "fallback", thinking_level="medium")),
        site=site or site_snapshot(),
    )

    @asynccontextmanager
    async def _set_runtime_ctx(**kwargs):
        stack.context_kwargs.update(kwargs)
        stack.events.append("context entered")
        try:
            yield stack.ctx
        finally:
            stack.events.append("context exited")

    @asynccontextmanager
    async def _open_checkpointer():
        yield stack.checkpointer

    async def _persist_ref(**_kwargs):
        stack.events.append("ref synced")

    def _build_result(**kwargs):
        stack.events.append("result built")
        return parse_agent_result(kwargs)

    record_claim = claim_recorder(stack.claimed)

    async def _claim(**kwargs):
        stack.events.append("merge request claimed")
        await record_claim(**kwargs)

    persist = AsyncMock(side_effect=_persist_ref)
    persist_extra = AsyncMock()
    reset = AsyncMock()
    load_extra_repos = AsyncMock(return_value=[])
    session_ref = AsyncMock(return_value="")
    record_submodules = AsyncMock()
    persist_submodules = AsyncMock()
    submodule_hints = AsyncMock(return_value=SubmoduleHints({}, {}, frozenset()))

    with (
        stub_sandbox_spec(stack.ctx.sandbox if isinstance(stack.ctx.sandbox, SandboxSpec) else None) as build_spec,
        _stub_live_relay(stack) as (configured, build_client, open_stream),
        patch("automation.agent.context.set_runtime_ctx", context or _set_runtime_ctx),
        patch("core.checkpointer.open_checkpointer", _open_checkpointer),
        patch.object(site_settings, "snapshot", return_value=stack.site) as snapshot,
        patch("automation.agent.agent_settings.resolve_agent_settings", stack.resolve),
        patch("automation.agent.graph.create_daiv_agent", new=AsyncMock(return_value=agent)) as create_agent,
        _stub_pools() as (plugins_for, skills_for),
        patch(
            "mcp_connectors.services.build_runtime_servers", return_value=RuntimeServers([("sentry", MagicMock())], [])
        ) as build_servers,
        patch(
            "automation.agent.mcp.toolkits.list_mcp_tools", new=AsyncMock(return_value=McpListing([], []))
        ) as list_tools,
        patch("automation.agent.utils.build_langsmith_config", return_value={"configurable": {}}) as langsmith,
        patch("sessions.executor.result.build_agent_result", side_effect=_build_result) as build_result,
        patch("automation.agent.usage_tracking.build_usage_summary", return_value=MagicMock(to_dict=dict)),
        patch.multiple(
            "sessions.executor.run",
            apersist_session_ref=persist,
            apersist_extra_repo_state=persist_extra,
            areset_session_ref=reset,
            aload_extra_repos=load_extra_repos,
            aget_session_ref=session_ref,
            arecord_fetched_submodules=record_submodules,
            apersist_submodule_state=persist_submodules,
        ),
        patch.object(SubmoduleHints, "aload", submodule_hints),
        patch.object(Ownerships, "aclaim", _claim),
        patch("sessions.executor.run._fast_forward", new=AsyncMock(return_value=None)) as fast_forward,
        patch(
            "sessions.executor.run.SessionJobDelegator.afor", new=AsyncMock(return_value=MagicMock())
        ) as delegator_for,
        patch(
            "sessions.executor.run.build_absolute_url", side_effect=lambda path: f"{SITE_URL}{path}"
        ) as build_absolute_url,
        patch(
            "automation.agent.workspace.session._seed_archives", AsyncMock(return_value=SessionSeed(empty_archive()))
        ),
    ):
        stack.build_spec = build_spec
        stack.build_client = build_client
        stack.configured = configured
        stack.open_stream = open_stream
        stack.snapshot = snapshot
        stack.create_agent = create_agent
        stack.build_servers = build_servers
        stack.plugins_for = plugins_for
        stack.skills_for = skills_for
        stack.list_tools = list_tools
        stack.langsmith = langsmith
        stack.build_result = build_result
        stack.persist = persist
        stack.persist_extra = persist_extra
        stack.reset = reset
        stack.load_extra_repos = load_extra_repos
        stack.session_ref = session_ref
        stack.record_submodules = record_submodules
        stack.persist_submodules = persist_submodules
        stack.submodule_hints = submodule_hints
        stack.build_absolute_url = build_absolute_url
        stack.delegator_for = delegator_for
        stack.fast_forward = fast_forward
        yield stack


def publisher_through_workspace(created: list, *, publishes: MergeRequest):
    """A ``GitChangePublisher`` stand-in that pushes through the shell of whatever workspace it is handed."""

    class _Publisher:
        def __init__(self, ctx, workspace, *, settings, session_links):
            self.workspace = workspace
            created.append(self)

        async def publish(self, *, merge_request: MergeRequest | None, as_draft: bool, scope=None):
            self.target = (merge_request, as_draft)
            await self.workspace.bash.run_commands(["git push origin HEAD"], fail_fast=True)
            return SimpleNamespace(
                merge_request=publishes, protected_branch_fallback_source=None, created_merge_request=False, recorded={}
            )

    return _Publisher


GUARD_REPLIES = {
    "echo 'Not today' >&2; exit 2": "`guard` blocked this message:\n\n```text\nNot today\n```",
    """echo '{"continue": false, "stopReason": "Not today"}'""": (
        "`guard` ended this turn:\n\n```text\nNot today\n```"
    ),
}
"""What a run replies, by the prompt hook of its plugin ``guard``."""


def guarded_agent(root: Path, command: str) -> CompiledStateGraph:
    """A real agent whose plugin ``guard`` has the prompt hook ``command``; its model says ``unguarded``."""
    plugins = (hook_plugin("guard", prompt_hook(command)),)
    workspace = FakeWorkspace(
        hooks=HookRunner(HookContainer(root)), plugins=SimpleNamespace(placed=plugins, unplaced=())
    )
    return create_agent(
        FakeListChatModel(responses=["unguarded"]),
        middleware=[PluginHooksMiddleware(workspace=workspace, texts=HookTexts.of(plugins))],
        checkpointer=InMemorySaver(),
        name="daiv",
    )
