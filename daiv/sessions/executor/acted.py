"""``Run.agent_acted_at``: when the agent first called a tool on a run's request, which decides whether the inbox
retries that request once the run failed (:mod:`sessions.inbox.complete`). The stamp lands before the tool runs, and a
failed stamp raises there, so no tool runs without it.

Until the stamp, LangChain calls the handler off the event loop: in its executor for an async tool, in the thread a
sync tool runs in. Either way the write runs on the run's loop, as the run's other writes do, and the tool waits for
it. Once stamped, the handler runs inline, as a no-op.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from django.utils import timezone

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.tracers.context import register_configure_hook

from sessions.models import Run

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Generator


class ToolCallHandler(BaseCallbackHandler):
    """Writes on the ``Run`` ``run_id`` as its agent calls tools, a subagent's included, through the run's ``loop``."""

    # Langchain gates tool events on ``ignore_agent``, so it stays unset.
    ignore_llm = ignore_chat_model = ignore_chain = ignore_retriever = ignore_retry = ignore_custom_event = True

    def __init__(self, run_id: str, loop: asyncio.AbstractEventLoop):
        self.run_id = run_id
        self.loop = loop

    def write(self, make_write: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Run a write on the run's loop and wait for it."""
        try:
            on_the_loop = asyncio.get_running_loop() is self.loop
        except RuntimeError:
            on_the_loop = False
        if on_the_loop:
            raise RuntimeError(f"a tool of run_id={self.run_id} ran on its event loop, which cannot wait for a write")
        asyncio.run_coroutine_threadsafe(make_write(), self.loop).result()


class FirstToolCallStamp(ToolCallHandler):
    """Stamps ``agent_acted_at`` when a tool starts, once."""

    raise_error = True

    def __init__(self, run_id: str, loop: asyncio.AbstractEventLoop):
        super().__init__(run_id, loop)
        self.stamped = False

    def on_tool_start(self, serialized: dict[str, Any], input_str: str, **kwargs: Any) -> None:
        if self.stamped:
            return
        self.write(self._astamp)
        self.stamped = self.run_inline = True

    async def _astamp(self) -> None:
        await Run.objects.filter(pk=self.run_id, agent_acted_at__isnull=True).aupdate(agent_acted_at=timezone.now())


# Once, at import: a hook registered per block would pile up in langchain's module-level hook list.
_first_tool_call_stamp: ContextVar[FirstToolCallStamp | None] = ContextVar("daiv_first_tool_call_stamp", default=None)
register_configure_hook(_first_tool_call_stamp, inheritable=True)


@contextmanager
def stamp_first_tool_call(run_id: str | None) -> Generator[None]:
    """Stamp ``run_id``'s ``agent_acted_at`` on the first tool called by a runnable invoked in the block, a subagent's
    included; nothing for a run with no row. Enter it on the run's event loop."""
    stamp = FirstToolCallStamp(run_id, asyncio.get_running_loop()) if run_id else None
    token = _first_tool_call_stamp.set(stamp)
    try:
        yield
    finally:
        _first_tool_call_stamp.reset(token)
