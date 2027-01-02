"""The setup steps of one run, from holding its slot to the agent's start, as its session page shows them.

The run executor keeps one ``SetupProgress`` per run, and the run's ``SandboxSession`` reports to it too. Every change
sends the whole list, so a page that missed one has only to take the next. The list holds ids, names and times: the page
words it in the reader's language, and no exception's text can reach it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Mapping

    type SetupListener = Callable[[dict[str, Any]], Awaitable[None]]

logger = logging.getLogger("daiv.agent")


def now_ms() -> int:
    return int(time.time() * 1000)


class SetupStep(StrEnum):
    WAKE = "wake"
    """Reuse the session's sandbox; ``reason`` is the ``SandboxAcquisition`` that says why it was not."""
    CLONE = "clone"
    """Clone ``repos`` at ``ref``, up to the archive a new sandbox is seeded with."""
    CONNECT = "connect"
    """List the tools of ``count`` MCP servers; ``missing`` names those that can't load or failed."""
    START = "start"
    """Start a new sandbox from the environment ``env``; a gap when it has no Docker though ``env`` turns it on."""
    COPY = "copy"
    """Seed the new sandbox."""
    UPDATE = "update"
    """Bring a reused sandbox's checkout up to ``ref``; ``result`` is the ``FastForward``."""
    HOOKS = "hooks"
    """Only listed when the hooks of some plugins can't run; ``missing`` names those plugins."""


class StepState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    GAP = "gap"
    """Done, but the run goes on without something."""
    SKIPPED = "skipped"
    STOPPED = "stopped"
    """Still running when setup failed elsewhere or was stopped."""
    FAILED = "failed"


class SetupOutcome(StrEnum):
    READY = "ready"
    FAILED = "failed"
    STOPPED = "stopped"


@dataclass
class _Entry:
    state: StepState = StepState.PENDING
    started_at: int | None = None
    ended_at: int | None = None
    values: dict[str, Any] = field(default_factory=dict)

    @property
    def took(self) -> int:
        return 0 if self.started_at is None or self.ended_at is None else self.ended_at - self.started_at

    def as_dict(self) -> dict[str, Any]:
        return {"state": self.state.value, "started_at": self.started_at, "ended_at": self.ended_at, **self.values}


class SetupProgress:
    """One run's list of setup steps.

    Nothing is sent before the first ``plan``, so a step that starts ahead of it takes its place in the list instead of
    showing alone. Once the list has ended, reports are ignored, all but :meth:`add_missing`. Sending is best-effort:
    the first failure is logged and stops it, and the run goes on.

    Args:
        on_change: Gets the whole list after each change.
        on_end: Gets the finished list, again when it changes after that; it handles its own errors.
    """

    def __init__(self, on_change: SetupListener | None = None, *, on_end: SetupListener | None = None) -> None:
        self._on_change = on_change
        self._on_end = on_end
        self._entries: dict[SetupStep, _Entry] = {}
        self._planned = False
        self._started_at = now_ms()
        self._ended_at: int | None = None
        self._outcome: SetupOutcome | None = None
        self._sending = asyncio.Lock()
        self._sent: dict[str, Any] | None = None

    @staticmethod
    def clone_of(repo_ids: Iterable[str], ref: str | None) -> dict[str, Any]:
        """The clone step's values."""
        return {"repos": [repo_id.rsplit("/", 1)[-1] for repo_id in repo_ids], "ref": ref or ""}

    def as_dict(self) -> dict[str, Any]:
        return {
            "started_at": self._started_at,
            "ended_at": self._ended_at,
            "outcome": self._outcome and self._outcome.value,
            "steps": [{"id": step.value, **entry.as_dict()} for step, entry in self._entries.items()],
        }

    def lists(self, step: SetupStep) -> bool:
        return step in self._entries

    async def plan(self, steps: Mapping[SetupStep, Mapping[str, Any]]) -> None:
        """List ``steps`` with their values. The first call sets the order; a later one adds the missing steps at the
        end and updates the values of the others."""
        if self._outcome is not None:
            return
        named = {step: self._entries.get(step) or _Entry() for step in steps}
        for step, values in steps.items():
            named[step].values |= values
        self._entries = self._entries | named if self._planned else named | self._entries
        self._planned = True
        await self._send()

    async def start(self, step: SetupStep, **values: Any) -> None:
        """Mark ``step`` running, listing it if it is not yet; one that already ran goes on from the time it took."""
        if self._outcome is not None:
            return
        entry = self._entries.setdefault(step, _Entry())
        if entry.state is not StepState.RUNNING:
            entry.state, entry.started_at, entry.ended_at = StepState.RUNNING, now_ms() - entry.took, None
        entry.values |= values
        await self._send()

    async def finish(self, step: SetupStep, state: StepState = StepState.DONE, **values: Any) -> None:
        """End ``step`` as ``state``; nothing happens unless it is running."""
        entry = self._entries.get(step)
        if entry is None or entry.state is not StepState.RUNNING:
            return
        entry.state, entry.ended_at = state, now_ms()
        entry.values |= values
        await self._send()

    @asynccontextmanager
    async def step(self, step: SetupStep, *, stays_open: bool = False, **values: Any) -> AsyncGenerator[None]:
        """Run the body as ``step``: failed when it raises, else done, unless the body ended it or it ``stays_open`` for
        later work to end. A cancelled body leaves it running, for ``end`` to stop."""
        await self.start(step, **values)
        try:
            yield
        except Exception:
            await self.finish(step, StepState.FAILED)
            raise
        if not stays_open:
            await self.finish(step)

    async def add_done(self, step: SetupStep, *, since: int, **values: Any) -> None:
        """List ``step``, which ran from ``since`` until now before the list could say so, ahead of the others."""
        if self._outcome is not None:
            return
        self._entries = {step: _Entry(StepState.DONE, since, now_ms(), values)} | self._entries
        await self._send()

    async def add_missing(self, step: SetupStep, names: Iterable[str]) -> None:
        """Add ``names`` to what the gap ``step`` names as missing, listing it if it is not yet, as one
        that took no time. A run can lose some of
        what it started with, so this also changes a list that has ended."""
        entry = self._entries.setdefault(step, _Entry(StepState.GAP))
        listed = entry.values.get("missing", [])
        if not (added := [name for name in names if name not in listed]):
            return
        entry.values["missing"] = [*listed, *added]
        await self._send()
        if self._outcome is not None and self._on_end is not None:
            await self._on_end(self.as_dict())

    async def drop(self, *steps: SetupStep) -> None:
        """Take out ``steps`` the run turned out not to need."""
        if self._outcome is not None:
            return
        self._entries = {step: entry for step, entry in self._entries.items() if step not in steps}
        await self._send()

    async def end(self, outcome: SetupOutcome) -> None:
        """Close the list; only the first call counts."""
        if self._outcome is not None:
            return
        self._outcome, self._ended_at = outcome, now_ms()
        for entry in self._entries.values():
            if entry.state is StepState.RUNNING:
                entry.state, entry.ended_at = StepState.STOPPED, self._ended_at
        await self._send()
        if self._on_end is not None:
            await self._on_end(self.as_dict())

    async def end_with(self, error: BaseException) -> None:
        """Close the list a raised ``error`` cut short: failed, or stopped when it is a cancellation."""
        await self.end(SetupOutcome.FAILED if isinstance(error, Exception) else SetupOutcome.STOPPED)

    async def _send(self) -> None:
        async with self._sending:
            listing = self.as_dict()
            if self._on_change is None or listing == self._sent or not (self._planned or self._outcome):
                return
            self._sent = listing
            try:
                await self._on_change(listing)
            except Exception:
                logger.exception("Could not send a run's setup steps; the run goes on without sending more")
                self._on_change = None
