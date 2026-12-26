from __future__ import annotations

import contextlib
import contextvars
import logging
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ag_ui.core import RunAgentInput
from ag_ui.core.events import CustomEvent, EventType, RunErrorEvent, StateSnapshotEvent
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.runnables.config import merge_configs

from automation.agent.provider_errors import provider_failure_of
from core.constants import RUN_FAILED_MESSAGE
from core.models import Provider

from .agui import STREAMED_STATE_KEYS, RuntimeContextLangGraphAGUIAgent
from .event_filter import SubagentEventFilter

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable
    from uuid import UUID

    from ag_ui.core.events import BaseEvent
    from langchain_core.runnables import RunnableConfig
    from langgraph.graph.state import CompiledStateGraph

    from automation.agent.context import RuntimeCtx

    from .relay import RunRelay

logger = logging.getLogger("daiv.sessions")

_driving_live_run: contextvars.ContextVar[RootOutcome | None] = contextvars.ContextVar("driving_live_run", default=None)


class _DropReraisedRunFailure(logging.Filter):
    """Drops ag-ui's logs of the graph's own exception, whatever their message, which ``ainvoke_live`` re-raises for
    the executor to report; ag-ui's other failures are still logged."""

    def filter(self, record: logging.LogRecord) -> bool:
        outcome = _driving_live_run.get()
        if outcome is None or outcome.error is None or not record.exc_info:
            return True
        return record.exc_info[1] is not outcome.error


logging.getLogger("ag_ui_langgraph.agent").addFilter(_DropReraisedRunFailure())


class LiveRunError(Exception):
    """The live stream ended without the graph returning or raising: ag-ui failed around it, or never ran it."""


def run_error_event(error: BaseException | None) -> RunErrorEvent:
    """The RUN_ERROR viewers see for a run that failed with ``error``: the provider's fixed message when a provider
    failure is tagged on it, else the generic one, which also stands in when that message can't be built (logged).
    Never the exception's text: anyone who can view the session can read its stream. A provider's frame also names
    the provider, so each viewer's page words the message in its own language."""
    if (failure := provider_failure_of(error)) is not None:
        try:
            return RunErrorEvent(
                type=EventType.RUN_ERROR,
                message=failure.message(),
                code=f"provider_{failure.kind}",
                provider=Provider.display_name_for(failure.provider_slug),
            )
        except Exception:
            logger.exception(
                "live: could not build the %s message for provider %s", failure.kind, failure.provider_slug
            )
    return RunErrorEvent(type=EventType.RUN_ERROR, message=RUN_FAILED_MESSAGE, code="run_failed")


def sanitize_run_error(event: BaseEvent, error: BaseException | None = None) -> BaseEvent:
    """``event``, with ``run_error_event(error)`` in place of ag-ui's RUN_ERROR, whose message is the raw exception
    text; ``error`` is the graph's own exception, when it raised one."""
    if event.type == EventType.RUN_ERROR:
        return run_error_event(error)
    return event


async def publish_event(run_relay: RunRelay, event: BaseEvent) -> None:
    """Serialize one AG-UI event to the relay, stamped with its emit time.

    The chat client clocks a turn's reasoning segments from ``timestamp`` (epoch ms): a
    rejoining browser replays the whole run at once, so its own clock would measure every
    thought as instantaneous. Only this side knows when the event actually happened.

    RAW events, MESSAGES_SNAPSHOT, every event's ``raw_event`` copy and every STATE_SNAPSHOT key but
    ``STREAMED_STATE_KEYS`` stay off the wire: no viewer reads them, and they carry the model's full input or the whole
    thread. The subagent filter reads them before this point.
    """
    if event.type in (EventType.RAW, EventType.MESSAGES_SNAPSHOT):
        return
    if isinstance(event, StateSnapshotEvent):
        snapshot = event.snapshot or {}
        event = event.model_copy(update={"snapshot": {k: v for k, v in snapshot.items() if k in STREAMED_STATE_KEYS}})
    event.timestamp = event.timestamp or int(time.time() * 1000)
    await run_relay.publish_event(event.model_dump_json(by_alias=True, exclude_none=True, exclude={"raw_event"}))


async def ainvoke_live(
    agent: CompiledStateGraph[Any, RuntimeCtx],
    graph_input: dict[str, Any],
    *,
    config: RunnableConfig,
    context: RuntimeCtx,
    recursion_limit: int,
    run_relay: RunRelay,
) -> dict[str, Any]:
    """Run ``agent`` as ``agent.ainvoke(graph_input, config=config, context=context)`` would, streaming its AG-UI
    events to ``run_relay`` as it goes.

    The graph's own outcome decides the call: its output is returned and its exception re-raised as is, though one
    that is not an ``Exception`` (the graph's run cancelled under it) raises ``LiveRunError``. Translation and the relay
    are best-effort: when ag-ui fails mid-run the graph still runs to its end, and its RUN_ERROR is published only if
    the graph does not return. The first relay failure is logged and ends the stream, so viewers fall back to the
    session's turns, and the run carries on unpublished. No graph run outlives the call. A RUN_ERROR is published with
    a fixed message (``sanitize_run_error``), since viewers other than the run's owner can read the stream. The caller
    opens the stream (``open_stream``) before the run's setup and ends it (``end_stream``) once the run has settled.
    """
    outcome = RootOutcome()
    publishing = True
    agui = RuntimeContextLangGraphAGUIAgent(
        name="DAIV",
        description="DAIV agent",
        graph=agent,
        config=merge_configs(
            {"recursion_limit": recursion_limit, **config}, {"callbacks": [outcome], "run_id": outcome.root_id}
        ),
        runtime_context=context,
        graph_input=graph_input,
    )
    run_input = RunAgentInput(
        thread_id=config["configurable"]["thread_id"],
        run_id=run_relay.run_id,
        state={},
        messages=[],
        tools=[],
        context=[],
        forwarded_props={},
    )
    withheld_error: RunErrorEvent | None = None
    token = _driving_live_run.set(outcome)
    try:
        async with contextlib.aclosing(SubagentEventFilter().apply(agui.run(run_input))) as events:
            async for event in events:
                if isinstance(event, RunErrorEvent) and outcome.error is None:
                    withheld_error = event
                    continue
                publishing = publishing and await _publish(
                    run_relay, publish_event(run_relay, sanitize_run_error(event, outcome.error))
                )
        if outcome.output is None and outcome.error is None and agui.graph_stream is not None:
            async for _ in agui.graph_stream:
                pass
    finally:
        _driving_live_run.reset(token)
        if agui.graph_stream is not None:
            await close_graph_stream(agui.graph_stream, thread_id=run_relay.thread_id, run_id=run_relay.run_id)
        if withheld_error is not None and outcome.output is None and publishing:
            await _publish(run_relay, publish_event(run_relay, sanitize_run_error(withheld_error, outcome.error)))
    if isinstance(outcome.error, Exception):
        raise outcome.error
    if outcome.error is not None:
        raise LiveRunError(f"the graph run ended with {type(outcome.error).__name__}") from outcome.error
    if outcome.output is not None:
        return outcome.output
    raise LiveRunError(withheld_error.message if withheld_error else "graph produced no result")


async def close_graph_stream(stream: AsyncGenerator[Any], *, thread_id: str, run_id: str) -> None:
    """Close the graph's stream, cancelling a graph run still going; a failure is logged, never raised over how the
    call ended."""
    try:
        await stream.aclose()
    except Exception:
        logger.exception("live: closing the graph run failed for thread_id=%s run_id=%s", thread_id, run_id)


async def publish_setup(run_relay: RunRelay, listing: dict[str, Any]) -> None:
    """Publish the run's setup steps so far (``SetupProgress.as_dict``)."""
    await publish_event(run_relay, CustomEvent(type=EventType.CUSTOM, name="daiv_setup", value=listing))


async def open_stream(run_relay: RunRelay) -> bool:
    """Clear what an earlier run left under this run id; ``False`` when the relay fails, which ends the stream."""
    return await _publish(run_relay, run_relay.clear())


async def end_stream(run_relay: RunRelay) -> None:
    """Publish the end sentinel, best-effort: a reader whose stream never ends still stops once the slot is released."""
    try:
        await run_relay.publish_end()
    except Exception:
        logger.warning(
            "live: could not end the run stream for thread_id=%s run_id=%s", run_relay.thread_id, run_relay.run_id
        )


async def _publish(run_relay: RunRelay, operation: Awaitable[None]) -> bool:
    """Run one relay write; a failure ends the stream so its viewers go back to fetching the session's turns."""
    try:
        await operation
    except Exception:
        logger.exception(
            "live: relay failed for thread_id=%s run_id=%s; the run carries on unpublished",
            run_relay.thread_id,
            run_relay.run_id,
        )
        await end_stream(run_relay)
        return False
    return True


class RootOutcome(AsyncCallbackHandler):
    """The root run's output or error: ag-ui reports a failed graph only as a RUN_ERROR with the exception's text.

    The root is the run started with ``root_id`` as its run id; it can have a parent of its own, the caller's
    LangSmith trace or callbacks.
    """

    run_inline = True
    ignore_llm = ignore_chat_model = ignore_agent = ignore_retriever = ignore_retry = ignore_custom_event = True

    def __init__(self) -> None:
        self.root_id = uuid4()
        self.output: dict[str, Any] | None = None
        self.error: BaseException | None = None

    async def on_chain_end(self, outputs: dict[str, Any], *, run_id: UUID, **kwargs: Any) -> None:
        if run_id == self.root_id:
            self.output = outputs

    async def on_chain_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        if run_id == self.root_id:
            self.error = error
