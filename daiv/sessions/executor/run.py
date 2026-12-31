import asyncio
import contextlib
import json
import logging
import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from django.urls import reverse
from django.utils import timezone

from asgiref.sync import sync_to_async
from redis.exceptions import RedisError
from redisvl.exceptions import RedisSearchError

from automation.agent.git_state import checkpointed_repo_publishes
from automation.agent.hooks.replies import PromptHooksNeverStartedError
from automation.agent.provider_errors import provider_failure_of
from automation.agent.session_links import SessionLinks
from automation.agent.setup_progress import SetupOutcome, SetupProgress
from automation.agent.validators import is_usable_default
from core import worker_shutdown
from core.constants import INTERRUPTED_MESSAGE, PROMPT_HOOKS_NEVER_STARTED_MESSAGE
from core.utils import build_absolute_url
from sessions.archive import aarchive_thread, arestore_thread
from sessions.artifacts import RunArtifactStore, bind_active_run
from sessions.delegation import SessionJobDelegator
from sessions.executor.acted import stamp_first_tool_call
from sessions.executor.edited import astart_edit_record, record_edits
from sessions.executor.lock import (
    RunStoppedError,
    SessionLockLostError,
    WorkerShutdownError,
    hold_session_lock,
    still_held,
)
from sessions.executor.recovery import recover_draft
from sessions.executor.setup import RunSetup
from sessions.executor.spec import RunHooks, RunOutcome
from sessions.inbox.ownership import Ownerships
from sessions.live.notify import asession_changed
from sessions.models import (
    MergeRequestOwnership,
    PublishStatus,
    Run,
    RunStatus,
    Session,
    SessionOrigin,
    publish_field_updates,
)
from sessions.multi_repo import (
    FetchedSubmodule,
    aload_extra_repos,
    aload_submodules,
    apersist_extra_repo_state,
    apersist_submodule_state,
    arecord_fetched_submodules,
)
from sessions.services import aget_session_ref, apersist_session_ref, areset_session_ref
from sessions.signal_defs import run_started
from sessions.spend_recording import RunSpendRecorder
from sessions.tool_media import RunToolMediaStore

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Sequence
    from contextlib import AbstractAsyncContextManager

    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.graph.state import CompiledStateGraph
    from langgraph.types import StateSnapshot
    from plugins.runs import RunPlugin
    from skills.catalog import SkillCatalog

    from automation.agent.agent_settings import AgentSettings
    from automation.agent.context import RepoHandle, RuntimeCtx
    from automation.agent.events import PublishResultRecorder
    from automation.agent.git_state import RepoPublish
    from automation.agent.publishers import PublishOutcome
    from automation.agent.usage_tracking import CostAwareUsageMetadataCallbackHandler
    from automation.agent.workspace.base import Workspace
    from automation.agent.workspace.browser import SandboxBrowser
    from automation.agent.workspace.git_manager import FastForward
    from automation.agent.workspace.session import SandboxSession
    from codebase.base import MergeRequest
    from sessions.executor.spec import RunSpec
    from sessions.live.relay import RunRelay

logger = logging.getLogger("daiv.sessions")

STREAM_HEARTBEAT_INTERVAL_S = 5.0
STOP_POLL_INTERVAL_S = 10.0
ARCHIVE_TIMEOUT_S = 30.0
_PUBLISHED = (PublishStatus.OPENED, PublishStatus.PUSHED)


class PersonRepoAccess:
    """What ``run_id``'s person may read and write, as DAIV's repository access records it (research R4, R14): a DAIV
    user by the rules of repository visibility and running, else a platform account by its mirrored access.

    The person is the run's attributed one, whatever ``acts_as_user`` says: its DAIV user, else its platform account,
    else, for a run DAIV started on its own, its session's platform account; no one answers no to everything. It is
    looked up on the first check, which the checkout makes in its worker thread, so a run whose repositories don't
    opt in never queries it, and every query is synchronous.
    """

    def __init__(self, run_id: str | None) -> None:
        self._run_id = run_id
        self._person: tuple[Any, str] | None = None

    def _resolve(self) -> tuple[Any, str]:
        if self._person is None:
            self._person = self._lookup()
        return self._person

    def _lookup(self) -> tuple[Any, str]:
        from codebase.conf import settings as codebase_settings
        from sessions.models import SessionOrigin

        if not self._run_id:
            return None, ""
        run = Run.objects.select_related("user", "session").filter(pk=self._run_id).first()
        if run is None:
            return None, ""
        if run.user is not None:
            return run.user, ""
        provider = codebase_settings.CLIENT.value
        if run.external_uid and run.external_provider == provider:
            return None, run.external_uid
        session = run.session
        if (
            run.trigger_type in SessionOrigin.daiv_authored()
            and session.external_uid
            and session.external_provider == provider
        ):
            return None, session.external_uid
        return None, ""

    def can_read(self, repo_id: str) -> bool:
        from codebase.authorization import can_view, platform_account_can_view

        user, uid = self._resolve()
        if user is not None:
            return can_view(user, repo_id)
        return bool(uid) and platform_account_can_view(uid, repo_id)

    def can_write(self, repo_id: str) -> bool:
        from codebase.authorization import can_run, platform_account_can_write

        user, uid = self._resolve()
        if user is not None:
            return can_run(user, repo_id)
        return bool(uid) and platform_account_can_write(uid, repo_id)

    def in_catalog(self, repo_id: str) -> bool:
        from codebase.authorization import is_catalogued

        return is_catalogued(repo_id)


@dataclass(frozen=True)
class SubmoduleHints:
    """What a session's earlier turns left for checking out its submodules: each root's working branches (research
    R19), the pins a ``submodule_merged`` run applies (R21), and the repositories whose merge request a pinned
    submodule's parent merged, which start again from their default branch."""

    branches: dict[str, dict[str, str]]
    pins: dict[str, dict[str, tuple[str, str]]]
    merged_parents: frozenset[str]

    @classmethod
    async def aload(cls, spec: RunSpec, extra_rows: Sequence[Any]) -> SubmoduleHints:
        """Best-effort: without them a submodule starts detached at the commit its parent records, and a pin is left
        for the parent's next publish to miss, so a failure is logged and the run goes on."""
        if spec.thread_id is None:
            return cls({}, {}, frozenset())
        try:
            return await cls._aload(spec, extra_rows)
        except Exception:
            logger.exception("executor: could not load the submodule hints of thread_id=%s", spec.thread_id)
            return cls({}, {}, frozenset())

    @classmethod
    async def _aload(cls, spec: RunSpec, extra_rows: Sequence[Any]) -> SubmoduleHints:
        from sessions.models import EventKind, InboxEvent

        rows = await aload_submodules(cast("str", spec.thread_id))
        events = (
            [e async for e in InboxEvent.objects.filter(run_id=spec.run_id, kind=EventKind.SUBMODULE_MERGED)]
            if spec.run_id
            else []
        )
        pins: dict[str, dict[str, tuple[str, str]]] = {}
        for event in events:
            payload = event.payload
            pins.setdefault(payload["root_repo_id"], {})[payload["path"]] = (
                payload["recorded_sha"],
                payload["merged_sha"],
            )
        merged = await cls._amerged_parents(spec, events, rows, extra_rows) if events else frozenset()
        branches: dict[str, dict[str, str]] = {}
        for row in rows:
            if row.ref and row.repo_id not in merged:
                branches.setdefault(row.root_repo_id, {})[row.path] = row.ref
        return cls(branches, pins, merged)

    @staticmethod
    async def _amerged_parents(
        spec: RunSpec, events: Sequence[Any], rows: Sequence[Any], extra_rows: Sequence[Any]
    ) -> frozenset[str]:
        """The parents of the pinned submodules whose merge request has merged, asked of the platform: the session's
        (its own, or else the one its latest run published), an extra repository's or an outer submodule's. One the
        platform can't answer for counts as open."""
        from codebase.clients import RepoClient
        from sessions.models import Run, Session

        by_repo = {row.repo_id: row for row in rows}
        merge_requests = {row.repo_id: row.merge_request_iid for row in extra_rows}
        merge_requests |= {row.repo_id: row.merge_request_iid for row in rows}
        merge_requests[spec.repo_id] = (
            await Session.objects.filter(thread_id=spec.thread_id).values_list("merge_request_iid", flat=True).afirst()
            or await Run.objects
            .filter(session_id=spec.thread_id)
            .that_published()
            .values_list("merge_request_iid", flat=True)
            .afirst()
        )
        merged: set[str] = set()
        client = RepoClient.create_instance()
        for event in events:
            row = by_repo.get(event.repo_id)
            parent = row.parent_repo_id if row is not None else event.payload["root_repo_id"]
            if parent in merged or not (iid := merge_requests.get(parent)):
                continue
            try:
                merge_request = await sync_to_async(client.get_merge_request)(parent, iid)
            except Exception:
                logger.exception("executor: could not read the merge request !%s of %s", iid, parent)
                continue
            if merge_request.merged:
                merged.add(parent)
        return frozenset(merged)


async def _arecord_submodules(thread_id: str, ctx: RuntimeCtx) -> None:
    """Note every submodule the checkout fetched on the session before the agent reads it, so the session is hidden
    from whoever can't read one (FR-027)."""
    fetched = []
    for root in ctx.repos:
        parents = {sub.submodule.path: sub.repo_id for sub in root.submodules if sub.submodule is not None}
        for sub in root.submodules:
            if (role := sub.submodule) is not None:
                parent = parents[role.parent_path] if role.parent_path else root.repo_id
                fetched.append(FetchedSubmodule(root.repo_id, parent, role.path, sub.repo_id))
    if fetched:
        await arecord_fetched_submodules(thread_id, fetched)


@dataclass(frozen=True)
class AgentRun:
    """The built agent and what it runs with. ``usage`` tallies the run's tokens and cost, subagents included.
    ``thread_id`` is the graph's thread: the session's, or a fresh one for a one-shot run. ``workspace`` is where the
    agent works; draft recovery publishes through it, and the executor releases its sandbox session. ``settings`` is
    what the run resolved once, and ``session_links`` the links to its session; draft recovery publishes with both.
    ``publish`` holds the last publish result the run dispatched. ``fast_forward`` is what bringing a warm sandbox's
    checkout up to the remote branch did before the agent started; ``None`` when nothing was tried (a fresh checkout,
    or a one-shot run)."""

    ctx: RuntimeCtx
    agent: CompiledStateGraph[Any, RuntimeCtx]
    config: RunnableConfig
    usage: CostAwareUsageMetadataCallbackHandler
    thread_id: str
    workspace: Workspace
    settings: AgentSettings
    session_links: SessionLinks | None
    publish: PublishResultRecorder | None = None
    fast_forward: FastForward | None = None


async def _acancel_requested(run_id: str) -> bool:
    """Whether the run was asked to stop; a failed read is logged and counts as not, so only a definitive request
    stops a live run."""
    try:
        return await Run.objects.acancel_requested(run_id)
    except Exception:
        logger.exception("Could not read whether run_id=%s was asked to stop", run_id)
        return False


async def execute_run(
    spec: RunSpec, hooks: RunHooks | None = None, *, should_stop: Callable[[], Awaitable[bool]] | None = None
) -> RunOutcome:
    """Run the agent once for ``spec``; the package docstring lists the order of the steps.

    ``should_stop`` defaults to whether ``RunManager.cancel`` asked the ``Run`` ``spec.run_id`` to stop. The worker's
    shutdown (``core.worker_shutdown``) stops the run as ``should_stop`` does, with ``WorkerShutdownError``, and a
    ``Run`` it stopped ends FAILED with ``INTERRUPTED_MESSAGE``.
    """
    hooks = hooks or RunHooks()
    if should_stop is None and spec.run_id:
        should_stop = partial(_acancel_requested, spec.run_id)
    entered = False
    try:
        async with _hold_slot(spec) as holder_id:
            entered = True
            return await _run_in_slot(spec, hooks, holder_id, should_stop)
    except Exception as exc:
        if not entered:
            await _notify_failure(hooks, exc)
        if spec.run_id and isinstance(exc, WorkerShutdownError):
            await _afinish_interrupted(spec.run_id)
        raise


async def _afinish_interrupted(run_id: str) -> None:
    """End the run a worker shutdown stopped as interrupted, so it neither reads as a failure nor waits for the
    stuck-run sweep. A failure is logged, never raised over the stop."""
    try:
        if (run := await Run.objects.filter(pk=run_id).afirst()) is not None:
            await Run.objects.afinish(
                run, RunStatus.FAILED, error_message=INTERRUPTED_MESSAGE, finished_at=timezone.now()
            )
    except Exception:
        logger.exception("Could not end run_id=%s as interrupted by the worker shutdown", run_id)


async def stream_run(
    spec: RunSpec,
    stream: Callable[[AgentRun], AsyncGenerator[Any]],
    hooks: RunHooks | None = None,
    *,
    should_stop: Callable[[], Awaitable[bool]],
) -> AsyncGenerator[Any]:
    """Run the agent once for ``spec`` and yield what ``stream`` makes of the built agent, as it comes.

    Consume it with ``contextlib.aclosing``: closing it early (a reader that went away) closes the stream and the
    run's context and skips ``on_success`` and ``on_failure``, as a cancellation mid-stream does; an error while the
    context closes is logged, never raised over the close or the cancellation. The package docstring lists the
    order of the steps.
    """
    hooks = hooks or RunHooks()
    entered = False
    interrupted: BaseException | None = None
    try:
        async with _hold_slot(spec, background_heartbeat=False) as holder_id:
            entered = True
            recovery = _Recovery()
            try:
                async with _agent_run(spec, hooks, recovery) as run:
                    try:
                        supervision = _StreamSupervision(run.thread_id, holder_id, should_stop)
                        async with contextlib.aclosing(supervision.supervised(stream(run))) as events:
                            async for event in events:
                                yield event
                    except (GeneratorExit, asyncio.CancelledError) as exc:
                        interrupted = exc
                        raise
                    except Exception as exc:
                        await _recover(spec, run, recovery, exc)
                        raise
                    outcome = await _after_run(spec, run)
            except Exception as exc:
                if interrupted is None:
                    await _arecord_failure(spec.run_id, exc)
                    await _notify_failure(
                        hooks, exc, draft_published=recovery.draft_published, snapshot=recovery.snapshot
                    )
                raise
            if hooks.on_success is not None:
                await hooks.on_success(outcome)
    except Exception as exc:
        if interrupted is not None:
            logger.exception("executor: failed to close the run for thread_id=%s", spec.thread_id)
            raise interrupted from None
        if not entered:
            await _notify_failure(hooks, exc)
        raise


def _hold_slot(spec: RunSpec, *, background_heartbeat: bool = True) -> AbstractAsyncContextManager[str | None]:
    """Hold the session's slot under the spec's policy; a one-shot run has no session, so it holds nothing."""
    if spec.thread_id is None:
        return nullcontext()
    return hold_session_lock(spec.lock, spec.thread_id, background_heartbeat=background_heartbeat)


class _StreamSupervision:
    """Keeps a streamed run's slot alive and stops its stream: when another holder took the slot, or on a stop request.

    It checks after an event, at most every ``STREAM_HEARTBEAT_INTERVAL_S``, and every ``STOP_POLL_INTERVAL_S`` while no
    event comes, as in a long tool call or a wait for a busy provider. A lost slot wins over a stop request: another
    holder owns the checkpoint now.
    """

    _ENDED = object()

    def __init__(self, thread_id: str, holder_id: str | None, should_stop: Callable[[], Awaitable[bool]]) -> None:
        self._thread_id = thread_id
        self._holder_id = holder_id
        self._should_stop = should_stop
        self._last_check = time.monotonic()
        self._wait: asyncio.Timeout | None = None
        self._stop: SessionLockLostError | RunStoppedError | None = None

    async def supervised(self, events: AsyncGenerator[Any]) -> AsyncGenerator[Any]:
        """Yield ``events`` until they end or have to stop, which raises and closes ``events``, abandoning the graph run
        inside it; an error while closing is logged, never raised over why the stream stopped."""
        silence = asyncio.create_task(self._watch_silence())
        try:
            while (event := await self._next(events)) is not self._ENDED:
                yield event
                if self._due(STREAM_HEARTBEAT_INTERVAL_S):
                    await self._check()
        finally:
            await _discard(silence)
            try:
                await events.aclose()
            except Exception:
                logger.exception("executor: failed to close the stream for thread_id=%s", self._thread_id)

    async def _next(self, events: AsyncGenerator[Any]) -> Any:
        if self._stop is not None:
            raise self._stop
        event = self._ENDED
        # A timeout rather than a task for the next event: ``events`` has to run in one task and one context throughout.
        wait = asyncio.timeout(None)
        try:
            async with wait:
                self._wait = wait
                event = await anext(events, self._ENDED)
        except Exception as err:
            if not wait.expired():
                raise
            if not isinstance(err, TimeoutError):
                logger.exception("executor: failed to close the stream for thread_id=%s", self._thread_id)
        finally:
            self._wait = None
        if wait.expired() and self._stop is not None:
            raise self._stop
        return event

    async def _watch_silence(self) -> None:
        while self._stop is None:
            await asyncio.sleep(STOP_POLL_INTERVAL_S)
            if not self._due(STOP_POLL_INTERVAL_S):
                continue
            try:
                await self._check()
            except (SessionLockLostError, RunStoppedError) as stop:
                self._stop = stop
                if self._wait is not None:
                    self._wait.reschedule(asyncio.get_running_loop().time())
            except Exception:
                # Safe to continue: the next check asks again.
                logger.exception("executor: could not check on the silent stream of thread_id=%s", self._thread_id)

    def _due(self, interval: float) -> bool:
        return time.monotonic() - self._last_check >= interval

    async def _check(self) -> None:
        self._last_check = time.monotonic()
        if self._holder_id is not None and not await still_held(self._thread_id, self._holder_id):
            raise SessionLockLostError(f"session lock for thread_id={self._thread_id} was taken over by another holder")
        if await self._should_stop():
            raise RunStoppedError(f"run for thread_id={self._thread_id} was asked to stop")


async def _run_in_slot(
    spec: RunSpec, hooks: RunHooks, holder_id: str | None, should_stop: Callable[[], Awaitable[bool]] | None
) -> RunOutcome:
    from sessions.live.publisher import publish_setup

    recovery = _Recovery()
    async with _live_relay(spec, holder_id) as run_relay:
        if run_relay is not None and hooks.on_setup is None:
            hooks = replace(hooks, on_setup=partial(publish_setup, run_relay))
        try:
            invoke = partial(_invoke, spec, hooks, recovery, run_relay)
            outcome = await _until_stopped(invoke, spec.thread_id, should_stop)
        except Exception as exc:
            await _arecord_failure(spec.run_id, exc)
            await _notify_failure(hooks, exc, draft_published=recovery.draft_published, snapshot=recovery.snapshot)
            raise
        if hooks.on_success is not None:
            await hooks.on_success(outcome)
    return outcome


async def _discard(task: asyncio.Future) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def _until_stopped(
    invoke: Callable[[], Coroutine[Any, Any, RunOutcome]],
    thread_id: str | None,
    should_stop: Callable[[], Awaitable[bool]] | None,
) -> RunOutcome:
    """Run ``invoke`` unless the worker's shutdown or ``should_stop`` asks to stop first, asking again every
    ``STOP_POLL_INTERVAL_S``.

    A stop request raises ``RunStoppedError``, ``WorkerShutdownError`` for the shutdown, after cancelling the
    invocation and waiting for it to close the run's context if it had started; an invocation that ends while
    ``should_stop`` is asked keeps its outcome.
    """

    async def stop_requested() -> type[RunStoppedError] | None:
        if worker_shutdown.requested():
            return WorkerShutdownError
        if should_stop is not None and await should_stop():
            return RunStoppedError
        return None

    if (stop := await stop_requested()) is not None:
        raise stop(f"run for thread_id={thread_id} was asked to stop before it started")
    task = asyncio.ensure_future(invoke())
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=STOP_POLL_INTERVAL_S)
            if not task.done() and (stop := await stop_requested()) is not None and not task.done():
                raise stop(f"run for thread_id={thread_id} was asked to stop")
        return task.result()
    finally:
        await _discard(task)


@asynccontextmanager
async def _live_relay(spec: RunSpec, holder_id: str | None) -> AsyncGenerator[RunRelay | None]:
    """The relay a session run streams to under its slot's holder id, from its setup on, ended once the run has
    settled; ``None`` for a one-shot run, or with no Redis or one that fails, which runs unpublished."""
    from core.redis import SOCKET_TIMEOUT_S, redis_connections
    from sessions.live.publisher import end_stream, open_stream
    from sessions.live.relay import RunRelay

    thread_id = spec.thread_id
    if thread_id is None or holder_id is None or not redis_connections.configured:
        yield None
        return
    try:
        client = redis_connections.build_async_client(socket_timeout=SOCKET_TIMEOUT_S)
    except Exception:
        logger.exception("executor: no run relay for thread_id=%s; the run carries on unpublished", thread_id)
        client = None
    if client is None:
        yield None
        return
    run_relay = RunRelay(thread_id, holder_id, client=client)
    try:
        yield run_relay if await open_stream(run_relay) else None
    finally:
        await end_stream(run_relay)
        try:
            await client.aclose()
        except Exception:
            logger.exception("executor: failed to close the run relay client for thread_id=%s", thread_id)


@dataclass
class _Recovery:
    """What draft recovery leaves for ``on_failure``: filled inside the run's context, read after it closes."""

    draft: PublishOutcome | None = None
    snapshot: StateSnapshot | None = None

    @property
    def draft_published(self) -> bool:
        return self.draft is not None


async def _invoke(spec: RunSpec, hooks: RunHooks, recovery: _Recovery, run_relay: RunRelay | None) -> RunOutcome:
    from automation.agent.utils import closing_reply_text

    async with _agent_run(spec, hooks, recovery) as run:
        try:
            result = await _ainvoke(run, spec, run_relay)
        except Exception as exc:
            await _recover(spec, run, recovery, exc)
            raise
        messages = result.get("messages")
        if not messages:
            raise ValueError(f"Agent returned no messages for repo_id={spec.repo_id}")
        return await _after_run(spec, run, response_text=closing_reply_text(messages))


async def _ainvoke(run: AgentRun, spec: RunSpec, run_relay: RunRelay | None) -> dict[str, Any]:
    """Invoke the agent, streaming its events to ``run_relay`` when the run has one."""
    from sessions.live.publisher import ainvoke_live

    messages = await spec.input_factory(run.fast_forward) if spec.input_factory is not None else spec.input_messages
    graph_input = {"messages": list(messages)}
    if run_relay is None:
        return await run.agent.ainvoke(graph_input, config=run.config, context=run.ctx)
    return await ainvoke_live(
        run.agent,
        graph_input,
        config=run.config,
        context=run.ctx,
        recursion_limit=run.settings.recursion_limit,
        run_relay=run_relay,
    )


async def _recover(spec: RunSpec, run: AgentRun, recovery: _Recovery, exc: Exception) -> None:
    """Publish a draft from the checkpoint after the agent or its stream raises ``exc``, if the spec asks for it, and
    re-read the checkpoint for ``on_failure``. Runs while the clone and the sandbox are still open. A run whose agent
    never read its message has no work to save."""
    if not spec.recover_draft or PromptHooksNeverStartedError.ended(exc):
        return
    recovery.draft = await recover_draft(
        run.ctx,
        run.agent,
        run.config,
        thread_id=run.thread_id,
        workspace=run.workspace,
        settings=run.settings,
        session_links=run.session_links,
        on_publish=run.publish.record if run.publish is not None else None,
    )
    recovery.snapshot = await _read_snapshot_after_recovery(run)
    if recovery.snapshot is not None:
        await _persist_sibling_state(spec, run, checkpointed_repo_publishes(recovery.snapshot.values))


async def _record_publish_result(
    run_id: str | None,
    publish: dict[str, Any] | None,
    draft: PublishOutcome | None,
    *,
    siblings: list[dict[str, Any]] | None = None,
    repo_id: str,
) -> None:
    """Write the run's publish result onto its ``Run`` once, however the run ended: the last one it dispatched, never
    the checkpoint's, which can still hold the previous run's. A draft merge request recovery opened replaces it,
    unless the publish failed: the failure then stays, with the draft's merge request beside it. ``siblings`` are the
    extra repositories' results, kept with the commits they pushed (``Run.sibling_pushed_shas``) so those are known as
    DAIV's. The merge history then tracks each repository the run published in, ``repo_id`` being the main one.
    Best-effort: logged, never raised."""
    opened_draft = draft is not None and draft.created_merge_request
    if opened_draft:
        from automation.agent.events import published_outcome_payload

        opened = published_outcome_payload(draft)
        if publish is not None and publish.get("status") == PublishStatus.FAILED:
            publish = {**opened, "status": publish["status"], "error_kind": publish["error_kind"]}
        else:
            publish = opened
    fields = publish_field_updates(publish)
    if opened_draft:
        fields["code_changes"] = True
    if siblings:
        fields["repo_publishes"] = siblings
        if pushed_shas := [sibling["pushed_sha"] for sibling in siblings if sibling.get("pushed_sha")]:
            fields["sibling_pushed_shas"] = pushed_shas
    if not run_id or not fields:
        return
    try:
        await Run.objects.filter(pk=run_id).aupdate(**fields)
    except Exception:
        logger.exception("executor: failed to record the publish result on run_id=%s", run_id)
    published = {sibling["repository"] for sibling in siblings or [] if sibling.get("status") in _PUBLISHED}
    if opened_draft or (publish or {}).get("status") in _PUBLISHED:
        published.add(repo_id)
    await _track_merge_history(run_id, published)


async def _track_merge_history(run_id: str, repo_ids: set[str]) -> None:
    from codebase.models import MergeHistorySync

    for repo_id in sorted(repo_ids):
        try:
            await sync_to_async(MergeHistorySync.objects.track)(repo_id)
        except Exception:
            # Safe to continue: the history's own listing of the bot user's merge requests finds the repository too.
            logger.exception("executor: failed to track the merge history of %s for run_id=%s", repo_id, run_id)


async def _run_plugins(spec: RunSpec) -> tuple[RunPlugin, ...]:
    from mcp_connectors.selection import effective_selection
    from plugins.runs import RunPlugin

    pool = await sync_to_async(RunPlugin.for_user)(spec.acting_user_id)
    selected = effective_selection(spec.plugin_overrides, pool, warn=True)
    return tuple(plugin for plugin in pool if plugin.name in selected)


async def _run_skills(spec: RunSpec) -> SkillCatalog:
    from skills.catalog import SkillCatalog

    catalog = await sync_to_async(SkillCatalog.for_user)(spec.acting_user_id)
    for skill in catalog.lost:
        logger.error(
            "executor: the files of uploaded skill %r are missing, so run_id=%s goes without it",
            skill.name,
            spec.run_id,
        )
    return catalog


@asynccontextmanager
async def _agent_run(spec: RunSpec, hooks: RunHooks, recovery: _Recovery) -> AsyncGenerator[AgentRun]:
    setup = RunSetup(hooks, spec.run_id)
    await astart_edit_record(spec.run_id)
    try:
        async with _prepared_run(spec, hooks, recovery, setup) as run:
            await setup.progress.end(SetupOutcome.READY)
            yield run
    except BaseException as exc:
        await setup.progress.end_with(exc)
        raise


@asynccontextmanager
async def _prepared_run(
    spec: RunSpec, hooks: RunHooks, recovery: _Recovery, setup: RunSetup
) -> AsyncGenerator[AgentRun]:
    # Deferred so importing this module never loads the agent stack.
    from langgraph.checkpoint.memory import InMemorySaver
    from mcp_connectors.services import build_runtime_servers
    from sandbox_envs.services import build_sandbox_spec

    from automation.agent.agent_settings import resolve_agent_settings
    from automation.agent.context import ExtraRepo, set_runtime_ctx
    from automation.agent.events import record_publish_result
    from automation.agent.graph import create_daiv_agent
    from automation.agent.middlewares.slash_commands import is_builtin_command, resets_thread, skips_sandbox
    from automation.agent.usage_tracking import track_usage_metadata
    from automation.agent.utils import build_langsmith_config
    from automation.agent.workspace.session import acquire_sandbox
    from core.checkpointer import open_checkpointer
    from core.site_settings import site_settings

    sandbox_spec = await build_sandbox_spec(spec.sandbox_env_id)
    logger.info(
        "executor: sandbox env=%s enabled=%s for thread_id=%s",
        spec.sandbox_env_id or "<global default>",
        sandbox_spec.enabled,
        spec.thread_id,
    )
    if spec.thread_id is None:
        thread_id, checkpoints = str(uuid.uuid4()), nullcontext(InMemorySaver())
    else:
        thread_id, checkpoints = spec.thread_id, open_checkpointer()
    plugins = await _run_plugins(spec)
    skills = await _run_skills(spec)
    extra_rows = await aload_extra_repos(spec.thread_id) if spec.thread_id is not None else []
    hints = await SubmoduleHints.aload(spec, extra_rows)
    main_ref = spec.ref
    if extra_rows and not main_ref:
        main_ref = await aget_session_ref(thread_id=thread_id) or None
    main_merged = spec.repo_id in hints.merged_parents
    servers = await sync_to_async(build_runtime_servers)(spec.acting_user_id, spec.mcp_overrides, plugins)
    async with AsyncExitStack() as run_contexts:
        mcp_listing = asyncio.create_task(setup.list_mcp_tools(servers))
        run_contexts.push_async_callback(_discard, mcp_listing)
        checkpointer = await run_contexts.enter_async_context(checkpoints)
        checkpointed = await _checkpointed_values(checkpointer, thread_id) if sandbox_spec.enabled else {}
        reuses_sandbox = bool(checkpointed.get("session_id"))
        extra_repos = [
            ExtraRepo(row.repo_id, "" if row.repo_id in hints.merged_parents else row.ref) for row in extra_rows
        ]
        await setup.plan(
            [spec.repo_id, *(row.repo_id for row in extra_rows)],
            main_ref,
            sandbox_spec,
            servers=servers,
            reuses=reuses_sandbox,
        )
        async with setup.cloning():
            ctx = await run_contexts.enter_async_context(
                set_runtime_ctx(
                    repo_id=spec.repo_id,
                    scope=spec.scope,
                    ref=None if main_merged else main_ref,
                    issue=spec.issue,
                    merge_request=None if main_merged else spec.merge_request,
                    fallback_ref_on_missing=spec.fallback_ref_on_missing,
                    extra_repos=extra_repos,
                    access=PersonRepoAccess(spec.run_id),
                    submodule_branches=hints.branches,
                    submodule_pins=hints.pins,
                    sandbox_spec=sandbox_spec,
                    acting_user_id=spec.acting_user_id,
                    plugins=plugins,
                    skills=skills,
                    run_id=spec.run_id,
                    references=spec.references,
                    defer_clone=reuses_sandbox,
                    message_ids=frozenset(message.id for message in spec.input_messages if message.id),
                    **spec.context_options,
                )
            )
        workspace = _build_workspace(ctx, setup.progress)
        logger.info("executor: %s for thread_id=%s", type(workspace).__name__, thread_id)
        handed_over = False
        try:
            await setup.context_ready(ctx, sandboxed=workspace.session is not None)
            if spec.thread_id is not None:
                await _arecord_submodules(spec.thread_id, ctx)
            if spec.fallback_ref_on_missing and main_ref and ctx.repo.ref != main_ref:
                await _repin_fallback_ref(thread_id, ctx.repo.ref)
            if hooks.on_context_ready is not None:
                await hooks.on_context_ready(ctx.repo.ref)
            if spec.run_id:
                await run_started.asend_robust(sender=Run, run_id=spec.run_id, loads_review=ctx.skills.loads_review)
            site = site_settings.snapshot()
            settings = resolve_agent_settings(site=site, repo=ctx.config, run=spec.overrides())
            model = settings.agent.names[0]
            thinking_level = settings.agent.thinking_level or ""
            await _persist_resolved_agent(spec, model=model, thinking_level=thinking_level)
            await _pin_first_agent(spec, model=model, thinking_level=thinking_level)
            session_links = await _abuild_session_links(spec.thread_id)
            if workspace.session is not None and not skips_sandbox(spec.input_messages, ctx, settings):
                ctx = await acquire_sandbox(workspace.session, ctx, checkpointed)
            else:
                await setup.without_sandbox()
            await workspace.aplace_skills()
            await workspace.aplace_plugins(ctx.plugins)
            if not is_builtin_command(spec.input_messages, ctx, settings):
                await setup.plugin_hooks(workspace, ctx.plugins)
            await workspace.aresolve_browser(site)
            fast_forward = await setup.update(partial(_fast_forward, spec, ctx, workspace))
            await _move_to_default_branch(
                spec, ctx, workspace, {extra.repo_id for extra in extra_repos if not extra.ref}
            )
            delegator = (
                await SessionJobDelegator.afor(spec.thread_id)
                if spec.thread_id is not None and settings.features.orchestration
                else None
            )
            agent = await create_daiv_agent(
                settings=settings,
                ctx=ctx,
                checkpointer=checkpointer,
                ask_user_enabled=spec.ask_user_enabled and spec.thread_id is not None,
                workspace=workspace,
                artifact_store=RunArtifactStore(),
                tool_media_store=RunToolMediaStore(),
                mcp_tools=await mcp_listing,
                session_links=session_links,
                is_merged=_is_merged,
                delegator=delegator,
                **spec.agent_options,
            )
            config = build_langsmith_config(
                ctx,
                trigger=spec.trigger,
                model=model,
                thinking_level=settings.agent.thinking_level,
                agent_name=agent.get_name(),
                extra_metadata=spec.extra_metadata,
                configurable={"thread_id": thread_id},
            )
            archiving = spec.thread_id is not None
            reset = resets_thread(spec.input_messages, ctx, settings)
            if archiving and not reset:
                await arestore_thread(agent, checkpointer, config)
            with (
                track_usage_metadata() as usage,
                record_publish_result() as publish,
                bind_active_run(spec.run_id),
                stamp_first_tool_call(spec.run_id),
                record_edits(spec.run_id, [handle.workspace_path for handle in ctx.repos]),
            ):
                recording = RunSpendRecorder(spec.run_id, usage) if spec.run_id is not None else nullcontext()
                async with recording:
                    run = AgentRun(
                        ctx=ctx,
                        agent=agent,
                        config=config,
                        usage=usage,
                        thread_id=thread_id,
                        workspace=workspace,
                        settings=settings,
                        session_links=session_links,
                        publish=publish,
                        fast_forward=fast_forward,
                    )
                    try:
                        yield run
                    except SessionLockLostError:
                        archiving = False
                        handed_over = await _handed_over(run)
                        raise
                    finally:
                        await _record_publish_result(
                            spec.run_id,
                            publish.payload,
                            recovery.draft,
                            siblings=list(publish.siblings.values()),
                            repo_id=spec.repo_id,
                        )
                        if archiving:
                            await _archive_thread(checkpointer, thread_id, reset=reset)
        except BaseException as exc:
            # Before the release below, which can take seconds the setup did not.
            await setup.progress.end_with(exc)
            raise
        finally:
            try:
                try:
                    if workspace.browser is not None:
                        await _release_browser(workspace.browser, stop=not handed_over, thread_id=thread_id)
                finally:
                    if workspace.session is not None and not handed_over:
                        await _release_sandbox(
                            workspace.session, resumable=spec.thread_id is not None, thread_id=thread_id
                        )
            finally:
                await _record_measurements(spec.run_id, ctx, workspace)


async def _fast_forward(spec: RunSpec, ctx: RuntimeCtx, workspace: Workspace) -> FastForward | None:
    """Bring the main repository's checkout up to the remote branch, which someone may have pushed to since the
    session's last run."""
    if spec.thread_id is None or ctx.repo.head_detached or not ctx.repo.ref:
        return None
    return await _catch_up(spec, workspace, ctx.repo)


async def _move_to_default_branch(spec: RunSpec, ctx: RuntimeCtx, workspace: Workspace, repo_ids: set[str]) -> None:
    """Bring the checkouts of the extra repositories ``repo_ids`` to the default branch the run starts them from. One
    left on the merged branch it had would publish the merged changes again."""
    for handle in ctx.extra_repos:
        if handle.repo_id in repo_ids:
            await _catch_up(spec, workspace, handle)


async def _catch_up(spec: RunSpec, workspace: Workspace, handle: RepoHandle) -> FastForward | None:
    """Bring ``handle``'s checkout in a warm sandbox up to its remote branch; a fresh one is already there.
    Best-effort: logged, and the run works from what it has."""
    from automation.agent.workspace.git_manager import PublishScope
    from automation.agent.workspace.session import SandboxAcquisition

    if workspace.session is None or workspace.session.acquisition is not SandboxAcquisition.WARM:
        return None
    try:
        git = await workspace.for_repo(handle).authenticated_git()
        return await git.fast_forward(handle.current_ref, scope=PublishScope.from_config(handle.config.checkout))
    except Exception:
        logger.exception(
            "executor: could not fast-forward the checkout of %s for thread_id=%s", handle.repo_id, spec.thread_id
        )
        return "unreachable"


async def _is_merged(merge_request: MergeRequest) -> bool:
    return await MergeRequestOwnership.objects.ais_merged_branch(
        merge_request.repo_id, merge_request.source_branch, merge_request_iid=merge_request.merge_request_id
    )


def _build_workspace(ctx: RuntimeCtx, progress: SetupProgress) -> Workspace:
    """A sandbox workspace when ``set_runtime_ctx`` opened a sandbox client (its session is acquired later, before the
    agent is built), else a disk workspace over the worker's clone."""
    from automation.agent.workspace.disk import DiskWorkspace
    from automation.agent.workspace.sandbox import SandboxWorkspace
    from automation.agent.workspace.session import SandboxSession

    sandbox_enabled = ctx.sandbox is not None and bool(ctx.sandbox.enabled)
    if sandbox_enabled != (ctx.sandbox_client is not None):
        raise ValueError("The run's sandbox spec and its sandbox client disagree: both or neither must be set")
    if ctx.sandbox is None or ctx.sandbox_client is None:
        return DiskWorkspace(ctx)
    return SandboxWorkspace(
        SandboxSession(
            ctx.sandbox_client,
            ctx.sandbox,
            credential_source=ctx.credential_source,
            fetched_submodules=ctx.fetched_submodules,
            progress=progress,
        )
    )


async def _abuild_session_links(thread_id: str | None) -> SessionLinks | None:
    """The session's absolute links; ``None`` for a one-shot run, which has no session, or when they can't be built: a
    link is cosmetic, so it never fails the run."""
    if thread_id is None:
        return None
    kwargs = {"thread_id": thread_id}
    try:
        return await sync_to_async(
            lambda: SessionLinks(
                detail=build_absolute_url(reverse("session_detail", kwargs=kwargs)),
                merge_request=build_absolute_url(reverse("session_merge_request", kwargs=kwargs)),
            )
        )()
    except Exception:
        logger.warning(
            "executor: could not build the session links for thread_id=%s; going on without them",
            thread_id,
            exc_info=True,
        )
        return None


async def _checkpointed_values(checkpointer: BaseCheckpointSaver, thread_id: str) -> dict[str, Any]:
    """The thread's last checkpoint values; empty for a thread with none (its first turn, or a one-shot run)."""
    checkpoint = await checkpointer.aget_tuple({"configurable": {"thread_id": thread_id}})
    if checkpoint is None:
        return {}
    return (checkpoint.checkpoint or {}).get("channel_values", {})


async def _handed_over(run: AgentRun) -> bool:
    """Whether the holder that took this run's slot over holds its container: the checkpoint still names it, as that
    holder's reuse leaves it. Stopping it would stop that turn; one the holder replaced is this run's to stop."""
    if run.workspace.session is None or (session_id := run.workspace.session.session_id) is None:
        return False
    try:
        snapshot = await run.agent.aget_state(config=run.config)
    except Exception:
        logger.exception(
            "executor: lost the slot for thread_id=%s and could not read its checkpoint; leaving sandbox session %s "
            "running, as the new holder may be using it",
            run.thread_id,
            session_id,
        )
        return True
    if snapshot.values.get("session_id") != session_id:
        return False
    logger.info(
        "executor: lost the slot for thread_id=%s; leaving sandbox session %s to its new holder",
        run.thread_id,
        session_id,
    )
    return True


async def _archive_thread(checkpointer: BaseCheckpointSaver, thread_id: str, *, reset: bool) -> None:
    """A failure, or a write slower than ``ARCHIVE_TIMEOUT_S``, is logged: archiving never fails a run that already
    ended, nor holds back its release."""
    try:
        async with asyncio.timeout(ARCHIVE_TIMEOUT_S):
            await aarchive_thread(checkpointer, thread_id, reset=reset)
    except Exception:
        logger.exception("executor: failed to archive thread_id=%s", thread_id)


async def _release_browser(browser: SandboxBrowser, *, stop: bool, thread_id: str) -> None:
    """``arelease`` logs its own failures and never raises one; anything it lets out is logged here.

    A run that lost its slot leaves the container running for the new holder (``stop=False``).
    """
    try:
        await browser.arelease(stop=stop)
    except Exception:
        logger.exception("executor: failed to release the browser for thread_id=%s", thread_id)


async def _release_sandbox(session: SandboxSession, *, resumable: bool, thread_id: str) -> None:
    """``release`` logs its own close errors; anything else it raises is logged here, so it never fails a finished run
    or replaces a failed run's error."""
    try:
        await session.release(resumable=resumable)
    except Exception:
        logger.exception("executor: failed to release the sandbox session for thread_id=%s", thread_id)


async def _repin_fallback_ref(thread_id: str, new_ref: str) -> None:
    """Point the session at the branch the clone fell back to, so the next turn doesn't ask for a branch that is
    gone. Best-effort: the fallback clone already succeeded, so a failed write must not abort the run."""
    try:
        await areset_session_ref(thread_id=thread_id, new_ref=new_ref)
    except Exception:
        logger.exception("executor: failed to reset session ref for thread_id=%s", thread_id)


async def _after_run(spec: RunSpec, run: AgentRun, *, response_text: str | None = None) -> RunOutcome:
    """``response_text`` is ``None`` for a stream, which has no invoke result: the checkpoint's closing reply
    stands in."""
    from automation.agent.questions import pending_question
    from automation.agent.usage_tracking import build_usage_summary
    from automation.agent.utils import closing_reply_text
    from sessions.executor.result import build_agent_result

    snapshot = await _read_snapshot(run)
    values = snapshot.values if snapshot is not None else {}
    messages = values.get("messages") or []
    if response_text is None:
        response_text = closing_reply_text(messages)
    merge_request = values.get("merge_request")
    published = bool(values.get("published"))
    sibling_publishes = checkpointed_repo_publishes(values)
    # An unread checkpoint must not pass for one that published nothing: that would pin a blank ref to the clone's.
    if spec.persist_ref and snapshot is not None:
        try:
            await apersist_session_ref(
                thread_id=run.thread_id,
                current_ref="" if run.ctx.repo.head_detached else run.ctx.repo.ref,
                merge_request=merge_request,
                published=published,
            )
        except Exception:
            logger.exception("executor: failed to persist session ref for thread_id=%s", run.thread_id)
    if spec.arm_watch and published and spec.run_id is not None:
        pushed_sha = (run.publish.payload or {}).get("pushed_sha") if run.publish is not None else None
        await _claim_merge_request(run, spec.run_id, merge_request, pushed_sha=pushed_sha or "")
    await _persist_sibling_state(spec, run, sibling_publishes)
    if spec.arm_watch and spec.run_id is not None:
        for publish in sibling_publishes:
            if publish.published:
                await _claim_merge_request(
                    run, spec.run_id, publish.merge_request, pushed_sha=publish.pushed_sha, repo_id=publish.repo_id
                )

    agent_result = build_agent_result(
        response=response_text,
        usage=build_usage_summary(run.usage).to_dict(),
        snapshot=snapshot,
        question=pending_question(messages),
        main_repo_id=spec.repo_id,
    )
    return RunOutcome(agent_result=agent_result, response_text=response_text, snapshot=snapshot)


async def _persist_sibling_state(spec: RunSpec, run: AgentRun, publishes: Sequence[RepoPublish]) -> None:
    """Keep each extra repository's branch and merge request on its row, so the next turn continues there, and each
    submodule's on its row whatever ``persist_ref`` says: only the session's own ref follows it."""
    if publishes and spec.persist_ref:
        try:
            await apersist_extra_repo_state(run.thread_id, publishes)
        except Exception:
            logger.exception("executor: failed to persist extra repository state for thread_id=%s", run.thread_id)
    if spec.thread_id is not None and any(publish.submodule_path for publish in publishes):
        try:
            await apersist_submodule_state(spec.thread_id, publishes)
        except Exception:
            logger.exception("executor: failed to persist submodule state for thread_id=%s", spec.thread_id)


async def _claim_merge_request(
    run: AgentRun, run_id: str, merge_request: Any, *, pushed_sha: str, repo_id: str | None = None
) -> None:
    """Claim the merge request the run published for its session, in ``repo_id`` when it is not the run's own, then
    judge the branch's CI at once: the push happened during publish, so its pipeline event can arrive before the claim
    exists. Best-effort: logged, never raised over a run that already published."""
    from sessions.tasks import evaluate_pipeline_watch_task

    try:
        ownership = await Ownerships.aclaim(
            run_id=run_id, merge_request=merge_request, pushed_sha=pushed_sha, repo_id=repo_id
        )
        if ownership is not None:
            await evaluate_pipeline_watch_task.aenqueue(repo_id=ownership.repo_id, ref=ownership.source_branch)
    except Exception:
        logger.exception(
            "executor: failed to claim the merge request of %s for thread_id=%s",
            repo_id or "the main repository",
            run.thread_id,
        )


async def _read_snapshot(run: AgentRun) -> StateSnapshot | None:
    """Read the finished run's checkpoint, or ``None`` when a transport or serialization error breaks the read: the
    agent already finished, so a Redis blip must not fail the run. The checkpointer's index search re-raises a
    Redis error as ``RedisSearchError``."""
    try:
        return await run.agent.aget_state(config=run.config)
    except RedisError, RedisSearchError, OSError, json.JSONDecodeError:
        logger.exception(
            "executor: failed to read the finished run's checkpoint for thread_id=%s; its merge request is lost to "
            "the result, the ref sync and the merge request claim",
            run.thread_id,
        )
        return None


async def _read_snapshot_after_recovery(run: AgentRun) -> StateSnapshot | None:
    """The re-read only feeds a failure-note footer, so any read error here is safe to swallow: the agent's own
    error is what must reach ``on_failure``, not this one."""
    try:
        return await run.agent.aget_state(config=run.config)
    except Exception:
        logger.warning(
            "executor: failed to read agent state after draft recovery for thread_id=%s", run.thread_id, exc_info=True
        )
        return None


async def _persist_resolved_agent(spec: RunSpec, *, model: str, thinking_level: str) -> None:
    """Overwrite the requested ``agent_model`` on the Run with the resolved one, so the detail view shows what ran
    instead of the "Auto" pill. Best-effort: a DB error is logged, never raised.
    """
    if not spec.run_id:
        return
    try:
        await Run.objects.filter(pk=spec.run_id).aupdate(agent_model=model, agent_thinking_level=thinking_level)
    except Exception:
        logger.exception("executor: failed to persist resolved agent model for thread_id=%s", spec.thread_id)


async def _pin_first_agent(spec: RunSpec, *, model: str, thinking_level: str) -> None:
    """Pin what this run resolved on a session started where the model picker shows, for each of the two the person
    left to the default, so a later change of default doesn't move the session. Not on any other session: chat and CI
    fix runs read ``Session.agent_model`` as its pin, and there nobody chose one. Nor from a max-mode run or one with a
    model of its own, nor when no run can use the model, which would lock the session on it.
    Best-effort: a DB error is logged, never raised.
    """
    if not spec.run_id or spec.thread_id is None or spec.use_max or spec.model_names or not is_usable_default(model):
        return
    session = Session.objects.filter(pk=spec.thread_id, origin__in=SessionOrigin.model_picked())
    pinned = 0
    try:
        if not spec.agent_model:
            pinned += await session.filter(agent_model="").aupdate(agent_model=model)
        if thinking_level and not spec.agent_thinking_level:
            pinned += await session.filter(agent_model=model, agent_thinking_level="").aupdate(
                agent_thinking_level=thinking_level
            )
    except Exception:
        logger.exception("executor: failed to pin the first run's agent model for thread_id=%s", spec.thread_id)
    if pinned:
        await asession_changed(spec.thread_id)


async def _record_measurements(run_id: str | None, ctx: RuntimeCtx, workspace: Workspace) -> None:
    """Record the run's clone time and sandbox acquisition on its ``Run``; empty for a disk run, ``NOT_ACQUIRED`` for a
    sandbox run that held no container. Temporary, read by operators only. Best-effort: a failed write is logged."""
    if not run_id:
        return
    acquisition = "" if workspace.session is None else workspace.session.acquisition
    try:
        updated = await Run.objects.filter(pk=run_id).aupdate(
            clone_seconds=ctx.repo.clone_seconds, sandbox_acquisition=acquisition
        )
        if not updated:
            logger.error("executor: no Run row %s to record run measurements on", run_id)
    except Exception:
        logger.exception("executor: failed to record run measurements for run_id=%s", run_id)


async def _arecord_failure(run_id: str | None, exc: BaseException) -> None:
    """Record on the run the reasons for ``exc`` that a person may read."""
    if run_id is None:
        return
    try:
        if PromptHooksNeverStartedError.ended(exc):
            await Run.objects.filter(pk=run_id).aupdate(error_message=PROMPT_HOOKS_NEVER_STARTED_MESSAGE)
            return
        failure = provider_failure_of(exc)
        if failure is not None:
            await Run.objects.filter(pk=run_id).aupdate(
                failure_kind=failure.kind, failure_provider=failure.provider_slug
            )
    except Exception:
        logger.exception("executor: failed to record why run_id=%s failed", run_id)


async def _notify_failure(
    hooks: RunHooks, exc: Exception, *, draft_published: bool = False, snapshot: StateSnapshot | None = None
) -> None:
    if hooks.on_failure is None:
        return
    try:
        await hooks.on_failure(exc, draft_published=draft_published, snapshot=snapshot)
    except Exception:
        logger.exception("executor: on_failure hook failed while handling %s", type(exc).__name__)
