"""``Run.edited_files``: whether the agent edited a file in one of the run's repositories, which tells a failed attempt
at code from a run that never tried. It is false from the run's start and true from its first successful edit. A run
from before it was recorded keeps it empty. An edit made only through a shell command isn't seen.

Recording it never fails a run: a write that failed is logged, and the next edit tries again.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from langchain_core.messages import ToolMessage
from langchain_core.tracers.context import register_configure_hook
from langgraph.types import Command

from sessions.executor.acted import ToolCallHandler
from sessions.models import Run

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable
    from uuid import UUID

logger = logging.getLogger("daiv.sessions")


class EditRecorder(ToolCallHandler):
    """Records the first successful call of a file tool on a path below one of ``roots``."""

    def __init__(self, run_id: str, loop: asyncio.AbstractEventLoop, *, tools: frozenset[str], roots: Iterable[str]):
        super().__init__(run_id, loop)
        self.tools = tools
        self.roots = tuple(f"{root.rstrip('/')}/" for root in roots)
        self.recorded = False
        self._paths: dict[UUID, str] = {}

    def on_tool_start(
        self,
        serialized: dict[str, Any],
        input_str: str,
        *,
        run_id: UUID,
        inputs: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        path = (inputs or {}).get("file_path")
        if not self.recorded and serialized.get("name") in self.tools and isinstance(path, str):
            self._paths[run_id] = self._normalized(path)

    @staticmethod
    def _normalized(path: str) -> str:
        """``path`` as the file tools read it, which take one without its leading slash."""
        return posixpath.normpath("/" + path.replace("\\", "/").lstrip("/"))

    def on_tool_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        self._paths.pop(run_id, None)

    def on_tool_end(self, output: Any, *, run_id: UUID, **kwargs: Any) -> None:
        path = self._paths.pop(run_id, None)
        if path is None or self.recorded or not path.startswith(self.roots) or self._failed(output):
            return
        try:
            self.write(self._arecord)
        except Exception:
            logger.exception("executor: failed to record an edit on run_id=%s", self.run_id)
            return
        self.recorded = self.run_inline = True

    @staticmethod
    def _failed(output: Any) -> bool:
        if isinstance(output, Command):
            messages = output.update.get("messages", []) if isinstance(output.update, dict) else []
        else:
            messages = [output]
        return any(isinstance(message, ToolMessage) and message.status == "error" for message in messages)

    async def _arecord(self) -> None:
        await Run.objects.filter(pk=self.run_id).aupdate(edited_files=True)


# Once, at import: a hook registered per block would pile up in langchain's module-level hook list.
_edit_recorder: ContextVar[EditRecorder | None] = ContextVar("daiv_edit_recorder", default=None)
register_configure_hook(_edit_recorder, inheritable=True)


async def astart_edit_record(run_id: str | None) -> None:
    """Note that ``run_id`` has edited nothing so far, unless an earlier attempt already recorded something."""
    if not run_id:
        return
    try:
        await Run.objects.filter(pk=run_id, edited_files__isnull=True).aupdate(edited_files=False)
    except Exception:
        logger.exception("executor: failed to start the record of edits on run_id=%s", run_id)


@contextmanager
def record_edits(run_id: str | None, roots: Iterable[str]) -> Generator[None]:
    """Set ``run_id``'s ``edited_files`` at the first file the agent edits below one of ``roots``, a subagent
    included; nothing for a run with no row. Enter it on the run's event loop."""
    from automation.agent.middlewares.file_system import WRITE_TOOL_NAMES

    recorder = EditRecorder(run_id, asyncio.get_running_loop(), tools=WRITE_TOOL_NAMES, roots=roots) if run_id else None
    token = _edit_recorder.set(recorder)
    try:
        yield
    finally:
        _edit_recorder.reset(token)
