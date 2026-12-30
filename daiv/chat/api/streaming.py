from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

from django.utils import timezone

from ag_ui.core.events import BaseEvent, CustomEvent, EventType, RunErrorEvent
from asgiref.sync import sync_to_async
from langchain_core.messages import HumanMessage, RemoveMessage
from langchain_core.runnables.config import merge_configs
from sessions.executor.lock import Held, SessionLock, SessionLockLostError
from sessions.executor.run import RunStoppedError, stream_run
from sessions.executor.spec import RunHooks, RunSpec
from sessions.inbox.chat_claim import ChatClaim
from sessions.inbox.complete import RunEnd
from sessions.inbox.drain import Drain
from sessions.inbox.render import RunInput
from sessions.live import relay
from sessions.live.agui import RuntimeContextLangGraphAGUIAgent
from sessions.live.event_filter import SubagentEventFilter
from sessions.live.publisher import RootOutcome, close_graph_stream, publish_setup, run_error_event, sanitize_run_error
from sessions.models import (
    CHAT_PROMPT_MAX_LENGTH,
    Run,
    RunStatus,
    SessionOrigin,
    agent_result_field_updates,
    stored_usage_superseded_q,
    usage_field_updates,
    usage_supersedes,
)

from automation.agent.usage_tracking import build_usage_summary
from codebase.base import Scope
from core.constants import CANCELLED_BY_USER_MESSAGE, INTERRUPTED_MESSAGE

from .threads import _last_user_message

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from ag_ui.core import RunAgentInput
    from sessions.executor.result import AgentResult
    from sessions.executor.run import AgentRun
    from sessions.executor.spec import RunOutcome

    from automation.agent.references import ExternalRef
    from automation.agent.usage_tracking import CostAwareUsageMetadataCallbackHandler

logger = logging.getLogger("daiv.chat")


async def start_chat_run(*, session_id: str, user_id, prompt: str, repo_id: str, ref: str, message_id: str = "") -> Run:
    """Record the chat turn as a RUNNING Run. Chat runs execute inline: no
    task_result, no QUEUED/READY phase.
    """
    return await Run.objects.acreate(
        session_id=session_id,
        trigger_type=SessionOrigin.CHAT,
        status=RunStatus.RUNNING,
        user_id=user_id,
        prompt=prompt[:CHAT_PROMPT_MAX_LENGTH],
        message_id=message_id,
        repo_id=repo_id,
        ref=ref,
        started_at=timezone.now(),
    )


async def finalize_chat_run(
    run: Run,
    *,
    success: bool,
    usage: dict | None,
    response_text: str,
    error_message: str = "",
    question: dict | None = None,
    agent_result: AgentResult | None = None,
    stopped: bool = False,
) -> None:
    """Terminal transition for a chat Run. Reuses ``usage_field_updates`` and ``agent_result_field_updates`` so
    the denormalization stays identical to the task-backed path (``Run.sync_from_task_result``). On failure,
    ``error_message`` is persisted so the run timeline shows a reason instead of a blank FAILED pill. A failed run its
    owner ``stopped`` records the stop in ``cancel_requested_at``, as ``RunManager.cancel`` does for a task-backed
    run, so the inbox dismisses the events it took instead of retrying them.
    """
    if not success:
        status = RunStatus.FAILED
    elif question is not None:
        status = RunStatus.WAITING_INPUT
    else:
        status = RunStatus.SUCCESSFUL
    update: dict[str, Any] = {"finished_at": timezone.now()}
    if status == RunStatus.FAILED and stopped:
        update["cancel_requested_at"] = update["finished_at"]
    if status == RunStatus.WAITING_INPUT:
        update["question"] = question
    if response_text:
        update["result_summary"] = response_text[:2000]
    if not success and error_message:
        update["error_message"] = error_message[:2000]
    if agent_result:
        update.update(agent_result_field_updates(agent_result))
    usage_fields = usage_field_updates(usage, run_ref=run.pk) if usage else {}
    if usage_fields:
        # The spend recorder writes these as calls finish; the larger total wins, as in ``Run.sync_from_task_result``.
        await run.arefresh_from_db(fields=list(usage_fields))
        if not usage_supersedes(run.total_tokens, usage_fields):
            usage_fields = {}
    if await Run.objects.afinish(run, status, **update, **usage_fields):
        return
    logger.warning(
        "finalize_chat_run: run=%s finished before its stream did; its %s outcome is dropped", run.pk, status
    )
    if usage_fields:
        # The tokens were spent whichever writer finished the run.
        await Run.objects.filter(stored_usage_superseded_q(usage_fields), pk=run.pk).aupdate(**usage_fields)


_ANSWER_EVENT_PREFIXES = ("TEXT_MESSAGE_", "THINKING_", "REASONING_", "TOOL_CALL_", "SUBAGENT_")


async def arelease_turn(thread_id: str, run_id: str) -> None:
    """Put back the inbox events the chat turn ``run_id`` took that its ``Run`` never took over (the turn ended before
    the clone was ready), release its slot, then drain the session's inbox, so a message sent meanwhile starts its run
    at once. Each failure is logged, never raised."""
    try:
        await ChatClaim(thread_id, run_id).arelease()
    except Exception:
        logger.exception(
            "chat: could not put back the inbox events of thread_id=%s; they return once it is idle", thread_id
        )
    try:
        await SessionLock.release(thread_id, run_id)
    except Exception:
        logger.exception("chat: failed to release run slot for thread_id=%s", thread_id)
        return
    await sync_to_async(Drain(thread_id).start_logged)()


@dataclass
class _Turn:
    """What a chat turn has recorded so far, filled in as the executor reaches each step."""

    usage: CostAwareUsageMetadataCallbackHandler | None = None
    response: str = ""
    error: str | None = None
    question: dict | None = None
    agent_result: AgentResult | None = None
    answered: bool = False
    in_thread: bool = False
    withdrawn: bool | None = None
    context_message_id: str | None = None

    @property
    def unanswered(self) -> bool:
        """No answer streamed and no model call finished, so taking the turn back loses nothing, spend included."""
        return not self.answered and not (self.usage is not None and self.usage.usage_metadata)

    @property
    def withdrawable(self) -> bool:
        """Stopped by its owner while still unanswered, with nothing of the turn left in the thread."""
        return self.error == CANCELLED_BY_USER_MESSAGE and self.unanswered and not self.in_thread

    def add_text(self, delta: str | None) -> None:
        """Buffer assistant text for ``result_summary``, capped at the 2000 chars ``finalize_chat_run`` keeps."""
        if delta and len(self.response) < 2000:
            self.response = (self.response + delta)[:2000]


class _ReportedRunError(Exception):
    """The AG-UI stream already carried this run's RUN_ERROR; raised once the stream ends so the executor fails the
    run without the chat sending a second one."""


@dataclass(frozen=True, kw_only=True)
class ChatRunStreamer:
    """AG-UI event generator for one chat turn, run through the executor's ``stream_run``; ``runner.run_to_relay``
    publishes it.

    Chat owns: the ``resolved_env`` and ``ref_fallback`` events, the ``Run`` row (recorded by the view before it
    answers, moved to the ref the clone lands on, finalized with token/cost usage), RUN_ERROR events with sanitized
    messages, and releasing the run slot the view claimed — after the ``Run`` row is final, so a new turn never finds
    this one still running. The inbox events the view took for the turn are linked to its ``Run`` once the clone is
    ready and reach the model as a hidden context message ahead of the person's words; once the slot is released, the
    session's inbox is drained, so a message sent meanwhile starts its run at once.
    """

    repo_id: str
    ref: str
    thread_id: str
    run_id: str
    input_data: RunAgentInput
    chat_run: Run
    user_id: int | None = None
    prompt: str = ""
    sandbox_environment_id: str | None = None
    agent_model: str | None = None
    agent_thinking_level: str | None = None
    mcp_overrides: dict = field(default_factory=dict)
    plugin_overrides: dict = field(default_factory=dict)
    external_refs: tuple[ExternalRef, ...] = ()
    # When set, ``{id, name, scope}`` of the env the view auto-resolved for this run.
    # The chat composer's locked pill is still showing "Auto" on the client; the
    # streamer's first emit swaps it to the real name without waiting for a page
    # refresh. ``None`` skips the emit — the view decides when emission is meaningful.
    auto_resolved_env: dict[str, str] | None = None
    _turn: _Turn = field(default_factory=_Turn, init=False, repr=False)

    def __post_init__(self) -> None:
        # The view passes thread_id/run_id alongside input_data; a future refactor
        # could desync them silently. Pin the invariant here.
        if self.thread_id != self.input_data.thread_id:
            raise ValueError(f"thread_id mismatch: {self.thread_id!r} vs input_data {self.input_data.thread_id!r}")
        if self.run_id != self.input_data.run_id:
            raise ValueError(f"run_id mismatch: {self.run_id!r} vs input_data {self.input_data.run_id!r}")

    @property
    def withdrawn(self) -> bool:
        """Its owner stopped the turn before DAIV answered, and the turn was taken back (``RunEnd.awithdraw``)."""
        return self._turn.withdrawn is True

    async def events(self) -> AsyncGenerator[BaseEvent]:
        turn = self._turn
        run_relay = relay.RunRelay(self.thread_id, self.run_id)
        finished = False
        try:
            # Before the clone, so the locked composer pill swaps "Auto" for the env's name at once and still shows
            # what would have run if setup fails.
            if self.auto_resolved_env is not None:
                yield CustomEvent(type=EventType.CUSTOM, name="resolved_env", value=self.auto_resolved_env)
            # Names the run's row so the page keys its live marker as a reload renders it.
            yield CustomEvent(type=EventType.CUSTOM, name="run_record", value={"id": str(self.chat_run.pk)})
            # Straight to the relay: setup runs before the executor's stream yields its first event.
            hooks = RunHooks(
                on_context_ready=self._on_context_ready,
                on_setup=partial(publish_setup, run_relay),
                on_success=partial(self._record_outcome, turn),
            )
            async with contextlib.aclosing(
                stream_run(
                    self._run_spec(), partial(self._agui_events, turn), hooks, should_stop=run_relay.cancel_requested
                )
            ) as stream:
                async for event in stream:
                    yield event
            finished = True
        except _ReportedRunError:
            pass
        except SessionLockLostError:
            logger.warning(
                "chat: lost run slot mid-stream (stale takeover) for thread_id=%s run_id=%s; stopping",
                self.thread_id,
                self.run_id,
            )
            turn.error = turn.error or INTERRUPTED_MESSAGE
            yield RunErrorEvent(type=EventType.RUN_ERROR, message=INTERRUPTED_MESSAGE, code="run_interrupted")
        except RunStoppedError:
            turn.error = CANCELLED_BY_USER_MESSAGE
            code = "run_withdrawn" if await self._withdraw(turn) else "run_cancelled"
            yield RunErrorEvent(type=EventType.RUN_ERROR, message=CANCELLED_BY_USER_MESSAGE, code=code)
        except asyncio.CancelledError, GeneratorExit:
            # A local Stop, a shutdown, or a reader that goes away: only a user Stop sets the cancel
            # flag, so it decides the recorded reason.
            if turn.error is None:
                turn.error = INTERRUPTED_MESSAGE
                with contextlib.suppress(Exception):
                    if await run_relay.cancel_requested():
                        turn.error = CANCELLED_BY_USER_MESSAGE
            raise
        except Exception as exc:
            # The exception stays in the server log: its text can carry internal names and paths.
            logger.exception("Chat run failed for thread_id=%s run_id=%s", self.thread_id, self.run_id)
            error = run_error_event(exc)
            turn.error = error.message
            yield error
        finally:
            await self._end_turn(turn, succeeded=finished)

    def _run_spec(self) -> RunSpec:
        return RunSpec(
            thread_id=self.thread_id,
            repo_id=self.repo_id,
            scope=Scope.GLOBAL,
            input_messages=(HumanMessage(content=self.prompt),),
            trigger="chat",
            lock=Held(holder_id=self.run_id),
            run_id=str(self.chat_run.pk),
            ref=self.ref or None,
            fallback_ref_on_missing=True,
            agent_model=self.agent_model,
            agent_thinking_level=self.agent_thinking_level,
            sandbox_env_id=self.sandbox_environment_id,
            use_max=False,
            acting_user_id=self.user_id,
            mcp_overrides=self.mcp_overrides,
            plugin_overrides=self.plugin_overrides,
            references=self.external_refs,
            persist_ref=True,
            arm_watch=True,
            extra_metadata={"override_source": "explicit" if self.agent_model else None},
        )

    async def _on_context_ready(self, ref: str) -> None:
        """Move the turn's ``Run`` to the ref the clone landed on and link the events the view took to it."""
        run = self.chat_run
        if run.ref != ref:
            await Run.objects.filter(pk=run.pk).aupdate(ref=ref)
            run.ref = ref
        await ChatClaim(self.thread_id, self.run_id).alink(run)

    async def _record_outcome(self, turn: _Turn, outcome: RunOutcome) -> None:
        """A turn that ended on a question keeps the rendered question as its summary, since the question
        itself was never streamed as text."""
        turn.agent_result = outcome.agent_result
        if (question := outcome.agent_result["question"]) is not None:
            turn.question = question
            turn.response = outcome.response_text

    async def _agui_events(self, turn: _Turn, run: AgentRun) -> AsyncGenerator[BaseEvent]:
        """The turn's AG-UI stream: a ``ref_fallback`` frame when the clone fell back or resolved a blank ref to the
        default branch, then the agent's events through the subagent filter, recorded on ``turn``. Raises
        ``_ReportedRunError`` after the last event when one of them was a RUN_ERROR, from the graph's own exception when
        it raised one. A turn its owner stops before any of the answer streamed is taken back out of the thread."""
        turn.usage = run.usage
        if run.ctx.repo.ref != self.ref:
            yield CustomEvent(
                type=EventType.CUSTOM, name="ref_fallback", value={"requested": self.ref, "using": run.ctx.repo.ref}
            )
        outcome = RootOutcome()
        agui = RuntimeContextLangGraphAGUIAgent(
            name="DAIV",
            description="DAIV agent",
            graph=run.agent,
            # ag-ui's run config otherwise carries langchain-core's default (25) over the limit graph.py binds.
            config=merge_configs(
                {"recursion_limit": run.settings.recursion_limit, **run.config},
                {"callbacks": [outcome], "run_id": outcome.root_id},
            ),
            runtime_context=run.ctx,
        )
        # The client echoes every user turn it shows, pre-/clear and failed ones included; ag-ui would append each one
        # the checkpoint lacks to the graph input.
        turn_message = _last_user_message(self.input_data)
        agui_input = self.input_data.model_copy(update={"messages": [turn_message] if turn_message else []})
        withdraw = False
        try:
            turn.in_thread = True
            await self._add_inbox_context(turn, run)
            async with contextlib.aclosing(SubagentEventFilter().apply(agui.run(agui_input))) as events:
                async for event in events:
                    if not turn.answered and event.type.startswith(_ANSWER_EVENT_PREFIXES):
                        # The executor checks the stop flag only every few seconds, so one set while DAIV thought
                        # could otherwise be seen once its answer had started.
                        if turn.unanswered and await self._stopped_by_owner():
                            withdraw = True
                            raise RunStoppedError(f"chat turn for thread_id={self.thread_id} was stopped unanswered")
                        turn.answered = True
                    event = sanitize_run_error(event, outcome.error)
                    if event.type in (EventType.TEXT_MESSAGE_CONTENT, EventType.TEXT_MESSAGE_CHUNK):
                        turn.add_text(getattr(event, "delta", None))
                    elif isinstance(event, RunErrorEvent):
                        turn.error = event.message
                    yield event
        except asyncio.CancelledError, GeneratorExit:
            withdraw = turn.unanswered and await self._stopped_by_owner()
            raise
        finally:
            if agui.graph_stream is not None:
                await close_graph_stream(agui.graph_stream, thread_id=self.thread_id, run_id=self.run_id)
            if withdraw:
                ids = (turn.context_message_id, turn_message.id if turn_message else None)
                turn.in_thread = not await self._clear_turn(run, ids)
        if turn.error is not None:
            raise _ReportedRunError from outcome.error if isinstance(outcome.error, Exception) else None

    async def _add_inbox_context(self, turn: _Turn, run: AgentRun) -> None:
        """Write what the session's inbox holds for this turn into the thread, ahead of the person's message. The
        turn runs without it when that fails: the person's request is what matters, and the events stay linked to
        the run."""
        try:
            run_input = await RunInput.aof_run(self.chat_run)
            # ``_on_context_ready`` moved ``chat_run.ref`` to the branch the clone landed on.
            branch = self.ref if self.chat_run.ref == self.ref else ""
            context = run_input.render(self.chat_run, fast_forward=run.fast_forward, branch=branch).context
            if context is not None:
                turn.context_message_id = context.id
                await run.agent.aupdate_state(run.config, {"messages": [context]}, as_node="model")
        except Exception:
            logger.exception("chat: could not add the inbox context for thread_id=%s", self.thread_id)

    async def _stopped_by_owner(self) -> bool:
        """Whether the turn is ending because its owner asked it to stop while it still held the session's slot: once
        another holder owns the slot, it owns the thread too. Never raises."""
        try:
            return await relay.RunRelay(self.thread_id, self.run_id).cancel_requested() and await SessionLock.heartbeat(
                self.thread_id, self.run_id
            )
        except Exception:
            logger.exception("chat: could not tell whether thread_id=%s was stopped by its owner", self.thread_id)
            return False

    async def _clear_turn(self, run: AgentRun, message_ids: tuple[str | None, ...]) -> bool:
        """Take the turn's messages back out of the thread; whether none is left there. Plugins' hooks whose text goes
        with them run again in the next turn. Never raises."""
        from automation.agent.middlewares.plugin_hooks import session_hooks_without

        try:
            state = await run.agent.aget_state(run.config)
            present = {message.id for message in state.values.get("messages", [])}
            removed = [message_id for message_id in message_ids if message_id and message_id in present]
            if removed:
                removals = [RemoveMessage(id=message_id) for message_id in removed]
                await run.agent.aupdate_state(
                    run.config, {"messages": removals, **session_hooks_without(state.values, removed)}
                )
        except Exception:
            logger.exception("chat: could not take the stopped turn back out of thread_id=%s", self.thread_id)
            return False
        return True

    async def _withdraw(self, turn: _Turn) -> bool:
        """Whether the turn is taken back: it is ``withdrawable`` and its ``Run`` row is gone (``RunEnd.awithdraw``).
        Decided once, so the code the page is sent and the row agree; never raises."""
        if turn.withdrawn is None:
            turn.withdrawn = turn.withdrawable
            if turn.withdrawn:
                try:
                    await RunEnd(self.chat_run).awithdraw()
                except Exception:
                    logger.exception("chat: failed to withdraw the stopped chat run for thread_id=%s", self.thread_id)
                    turn.withdrawn = False
        return turn.withdrawn

    async def _end_turn(self, turn: _Turn, *, succeeded: bool) -> None:
        """Withdraw or finalize the ``Run`` row, then ``arelease_turn``; each failure is logged, never raised over how
        the turn ended."""
        if not await self._withdraw(turn):
            try:
                await finalize_chat_run(
                    self.chat_run,
                    success=succeeded,
                    usage=build_usage_summary(turn.usage).to_dict() if turn.usage is not None else None,
                    response_text=turn.response,
                    error_message=turn.error or "",
                    question=turn.question,
                    agent_result=turn.agent_result,
                    stopped=turn.error == CANCELLED_BY_USER_MESSAGE,
                )
            except Exception:
                logger.exception("chat: failed to finalize chat run for thread_id=%s", self.thread_id)
        await arelease_turn(self.thread_id, self.run_id)
