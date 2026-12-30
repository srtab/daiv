"""What the executor reports of a run's setup: the steps it plans, and how its clone, its MCP servers and its checkout's
update went. The run's ``SandboxSession`` reports the sandbox steps to the same ``SetupProgress``. The finished list is
kept on the run (``Run.setup``), so its page shows the same after a reload."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from plugins.conf import settings as plugins_settings

from automation.agent.setup_progress import SetupProgress, SetupStep, StepState, now_ms
from sessions.models import Run

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable

    from langchain_core.tools import BaseTool
    from mcp_connectors.services import RuntimeServers
    from plugins.runs import RunPlugin
    from sandbox_envs.spec import SandboxSpec

    from automation.agent.context import RuntimeCtx
    from automation.agent.workspace.base import Workspace
    from automation.agent.workspace.git_manager import FastForward
    from sessions.executor.spec import RunHooks


logger = logging.getLogger("daiv.sessions")


class RunSetup:
    """One run's setup report.

    Args:
        hooks: The run's hooks; ``on_setup`` gets the list after each change.
        run_id: The ``Run`` that keeps the finished list; ``None`` keeps none.
    """

    def __init__(self, hooks: RunHooks, run_id: str | None) -> None:
        self.progress = SetupProgress(hooks.on_setup, on_end=self._save)
        self._run_id = run_id
        self._since = 0

    @property
    def _reuses(self) -> bool:
        return self.progress.lists(SetupStep.WAKE)

    async def plan(
        self, repo_ids: Iterable[str], ref: str | None, sandbox: SandboxSpec, *, servers: RuntimeServers, reuses: bool
    ) -> None:
        """List the steps the run starts with; ``reuses`` says its checkpoint names a sandbox to wake."""
        connect: dict[SetupStep, dict[str, Any]] = (
            {SetupStep.CONNECT: {"count": servers.total}} if servers.total else {}
        )
        if reuses:
            steps = {SetupStep.WAKE: {}, **connect, SetupStep.UPDATE: {"ref": ref or ""}}
        else:
            steps = {SetupStep.CLONE: SetupProgress.clone_of(repo_ids, ref), **connect}
            if sandbox.enabled:
                steps |= {SetupStep.START: {"env": sandbox.name}, SetupStep.COPY: {}}
        await self.progress.plan(steps)

    async def list_mcp_tools(self, servers: RuntimeServers) -> list[BaseTool]:
        from automation.agent.mcp.toolkits import list_mcp_tools

        if not servers.total:
            return []
        async with self.progress.step(SetupStep.CONNECT, count=servers.total):
            listing = await list_mcp_tools(servers.servers)
            if missing := [*servers.skipped, *listing.failed]:
                await self.progress.finish(SetupStep.CONNECT, StepState.GAP, missing=missing)
        return listing.tools

    @asynccontextmanager
    async def cloning(self) -> AsyncGenerator[None]:
        """Run the body, which enters the run's context, as the clone step. It stays open: a new sandbox's archive is
        still to come. A run that reuses a sandbox puts its clone off, so it has no step yet."""
        if self._reuses:
            self._since = now_ms()
            yield
            return
        async with self.progress.step(SetupStep.CLONE, stays_open=True):
            yield

    async def context_ready(self, ctx: RuntimeCtx, *, sandboxed: bool) -> None:
        """Take from the run's context what the plan could not know."""
        if not self._reuses:
            await self.progress.plan({SetupStep.CLONE: {"ref": ctx.repo.ref}})
        elif cloned := [handle for handle in ctx.repos if handle.clone_seconds is not None]:
            clone = SetupProgress.clone_of((handle.repo_id for handle in cloned), cloned[0].ref)
            await self.progress.add_done(SetupStep.CLONE, since=self._since, **clone)
        if not sandboxed:
            await self.without_sandbox()
        elif self._reuses:
            if ctx.repo.head_detached or not ctx.repo.ref:
                await self.progress.drop(SetupStep.UPDATE)
            else:
                await self.progress.plan({SetupStep.UPDATE: {"ref": ctx.repo.current_ref}})

    async def without_sandbox(self) -> None:
        await self.progress.drop(SetupStep.WAKE, SetupStep.START, SetupStep.COPY, SetupStep.UPDATE)
        await self.progress.finish(SetupStep.CLONE)

    async def update(self, fast_forward: Callable[[], Awaitable[FastForward | None]]) -> FastForward | None:
        """Run ``fast_forward`` as the update step, if the run still has one: the sandbox it reuses holds a branch."""
        if not self.progress.lists(SetupStep.UPDATE):
            return await fast_forward()
        async with self.progress.step(SetupStep.UPDATE):
            result = await fast_forward()
            state = StepState.GAP if result == "unreachable" else StepState.DONE
            await self.progress.finish(SetupStep.UPDATE, state, result=result)
        return result

    async def plugin_hooks(self, workspace: Workspace, plugins: Iterable[RunPlugin]) -> None:
        """List the hooks step when some of ``plugins``, the run's, have hooks that ``workspace`` won't run."""
        if plugins_settings.HOOKS_ENABLED and workspace.hooks is not None:
            plugins = workspace.plugins.unplaced
        if missing := [plugin.name for plugin in plugins if plugin.manifest.hooks]:
            await self.progress.add_gap(SetupStep.HOOKS, missing=missing)

    async def _save(self, listing: dict[str, Any]) -> None:
        if self._run_id is None:
            return
        try:
            await Run.objects.filter(pk=self._run_id).aupdate(setup=listing)
        except Exception:
            logger.exception("executor: failed to record the setup steps on run_id=%s", self._run_id)
