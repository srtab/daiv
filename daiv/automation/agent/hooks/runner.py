from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from typing import TYPE_CHECKING, NamedTuple

import httpx
from plugins.conf import settings
from plugins.hooks import HookMatcher

from automation.agent.hooks.answers import HookAnswer, HookFailedError, HookResult
from automation.agent.hooks.command import HookCall, HookCommand
from automation.agent.hooks.replies import CALL_BLOCKED, CALL_NEEDS_PERSON

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Sequence

    from plugins.runs import RunPlugin

    from automation.agent.hooks.events import HookEvent
    from automation.agent.hooks.replies import Stop
    from automation.agent.hooks.texts import HookText
    from automation.agent.hooks.tools import Rewrite
    from automation.agent.workspace.sandbox_backend import SandboxFileBackend
    from core.sandbox.schemas import RunCommandsResponse

logger = logging.getLogger("daiv.agent")


class _NoAnswersError(Exception):
    """No hook of the event gave an answer.

    Args:
        reason: Why, for the log.
        may_have_run: Whether the sandbox may have run the event's command all the same.
    """

    def __init__(self, reason: str, *, may_have_run: bool = False) -> None:
        super().__init__(reason)
        self.may_have_run = may_have_run


class PluginStop(NamedTuple):
    """A hook of ``plugin`` that stopped the message, the call or the turn, and the hook's reason."""

    plugin: RunPlugin
    stop: Stop
    reason: str


class PluginRewrite(NamedTuple):
    """What a hook of ``plugin`` made of a call's input."""

    plugin: RunPlugin
    rewrite: Rewrite


class PluginReplacement(NamedTuple):
    """The text that a hook of ``plugin`` put in place of a call's result."""

    plugin: RunPlugin
    text: str


class HookOutcome(NamedTuple):
    """What the hooks of an event came to: their text, the plugins that were asked, the hooks that stopped something, in
    order, the new input of a call that counts: the first DAIV can't use, or else the last, and the last replacement of
    a call's result. A plugin that wasn't asked has hooks that never started."""

    texts: list[HookText]
    asked: list[RunPlugin]
    stops: tuple[PluginStop, ...] = ()
    change: PluginRewrite | None = None
    replacement: PluginReplacement | None = None

    @property
    def blocks(self) -> tuple[PluginStop, ...]:
        """The hooks that blocked, as far as they were the strictest."""
        blocks = [stop for stop in self.stops if stop.stop.is_block]
        strictest = min((stop.stop.rank for stop in blocks), default=0)
        return tuple(stop for stop in blocks if stop.stop.rank == strictest)

    @property
    def ending(self) -> PluginStop | None:
        """The first hook that ended the turn."""
        return next((stop for stop in self.stops if not stop.stop.is_block), None)

    @property
    def refusal(self) -> str | None:
        """What a tool call that doesn't run returns, in DAIV's words only; ``None`` when it runs."""
        if self.blocks:
            needs_person = self.blocks[0].stop.needs_person
            return f"{CALL_BLOCKED} {CALL_NEEDS_PERSON}" if needs_person else CALL_BLOCKED
        if self.change is not None and self.change.rewrite.args is None:
            return f"{CALL_BLOCKED} {self.change.rewrite.why}"
        return None

    @property
    def decisive(self) -> PluginStop | None:
        """The stop the reply names: a block before an ended turn, and the first of each."""
        return next(iter((*self.blocks, *self.stops)), None)


class HookRunner:
    """Runs the hooks of plugins in the run's sandbox, those of one event in one command, and one command at a time.

    Args:
        backend: The sandbox.
        on_given_up: Gets the plugin of a hook that the run stops asking because it keeps timing out.
    """

    BUSY_SECONDS = 60
    RETRY_SECONDS = 1
    MAX_TIMEOUTS = 3

    def __init__(
        self, backend: SandboxFileBackend, on_given_up: Callable[[RunPlugin], Awaitable[None]] | None = None
    ) -> None:
        self._backend = backend
        self._on_given_up = on_given_up
        self._one_command = asyncio.Lock()
        self._timeouts: Counter[tuple[int | None, int]] = Counter()
        self._matched: dict[tuple[str, str], bool] = {}

    async def arun(self, event: HookEvent, plugins: Sequence[RunPlugin], *, run_id: str | None) -> HookOutcome:
        """Run the hooks of ``plugins`` that match ``event``. Never raises for a hook or a sandbox that failed.

        Args:
            event: What happened.
            plugins: The plugins to ask, whose roots are in place.
            run_id: The run, for the log.
        """
        matching = await asyncio.to_thread(self._calls, event, plugins)
        if not matching:
            return HookOutcome([], list(plugins))
        async with self._one_command:
            if not (calls := [call for call in matching if not self._is_given_up(call)]):
                return HookOutcome([], list(plugins))
            return await self._outcome(event, calls, plugins, run_id)

    async def amatches(self, event: HookEvent, plugins: Sequence[RunPlugin]) -> bool:
        """Whether :meth:`arun` would ask any hook of ``plugins``."""
        calls = await asyncio.to_thread(self._calls, event, plugins)
        return any(not self._is_given_up(call) for call in calls)

    async def _outcome(
        self, event: HookEvent, calls: list[HookCall], plugins: Sequence[RunPlugin], run_id: str | None
    ) -> HookOutcome:
        command = HookCommand(calls)
        try:
            answers = await self._answers(command, event)
        except _NoAnswersError as error:
            called = {call.plugin.plugin_id for call in calls}
            logger.error(
                "The %s hooks of the plugins %s %s in run %s: %s",
                event.name,
                sorted(called, key=str),
                "lost their answers" if error.may_have_run else "never started",
                run_id,
                error,
            )
            if not error.may_have_run:
                return HookOutcome([], [plugin for plugin in plugins if plugin.plugin_id not in called])
            results = [event.failure(call.hook) for call in calls]
        else:
            results = []
            for number, call in enumerate(calls):
                answer = answers.get(number, HookAnswer())
                results.append(self._result(event, call, answer, run_id))
                await self._count_timeouts(call, answer)
        answered = [(call.plugin, result) for call, result in zip(calls, results, strict=True)]
        stops = tuple(PluginStop(plugin, stop, reason) for plugin, result in answered for stop, reason in result.stops)
        changes = [PluginRewrite(plugin, result.rewrite) for plugin, result in answered if result.rewrite is not None]
        unusable = (change for change in changes if change.rewrite.args is None)
        replacements = [
            PluginReplacement(plugin, result.replacement)
            for plugin, result in answered
            if result.replacement is not None
        ]
        outcome = HookOutcome(
            [],
            list(plugins),
            stops,
            next(unusable, changes[-1] if changes else None),
            replacements[-1] if replacements else None,
        )
        return outcome._replace(texts=event.texts(answered, outcome))

    def _calls(self, event: HookEvent, plugins: Iterable[RunPlugin]) -> list[HookCall]:
        return [
            HookCall(plugin, hook, position, event.limit(hook.timeout))
            for plugin in plugins
            for position, hook in enumerate(plugin.manifest.hooks[: settings.MAX_HOOKS], start=1)
            if hook.event == event.name
            and any(self._matches(hook.matcher, name) for name in event.names)
            and event.fits(hook)
        ]

    def _matches(self, matcher: str, name: str) -> bool:
        """As :meth:`HookMatcher.matches`, which a costly pattern can take a while for, once a run for each name."""
        key = (matcher, name)
        if key not in self._matched:
            self._matched[key] = HookMatcher(matcher).matches(name)
        return self._matched[key]

    def _is_given_up(self, call: HookCall) -> bool:
        return not call.hook.blocks_on_failure and self._timeouts[self._key(call)] >= self.MAX_TIMEOUTS

    async def _count_timeouts(self, call: HookCall, answer: HookAnswer) -> None:
        """Count the timeouts in a row of the hook of ``call``. An ``answer`` that got lost says nothing about them."""
        if answer.exit_code is None:
            return
        key = self._key(call)
        self._timeouts[key] = self._timeouts[key] + 1 if answer.timed_out else 0
        if not self._is_given_up(call):
            return
        logger.warning(
            "The %s hook %d of plugin %s timed out %d times in a row; the run doesn't ask it again",
            call.hook.event,
            call.position,
            call.plugin.plugin_id,
            self.MAX_TIMEOUTS,
        )
        if self._on_given_up is not None:
            await self._on_given_up(call.plugin)

    @staticmethod
    def _key(call: HookCall) -> tuple[int | None, int]:
        return call.plugin.plugin_id, call.position

    async def _answers(self, command: HookCommand, event: HookEvent) -> dict[int, HookAnswer]:
        deadline = time.monotonic() + self.BUSY_SECONDS
        for file in ((command.event_path, event.as_json()), (command.script_path, command.script.encode())):
            (upload,) = await self._once_free(lambda file=file: self._backend.aupload_files([file]), deadline)
            if upload.error:
                raise _NoAnswersError("the sandbox refused the event's files")
        started = 0.0

        async def run() -> RunCommandsResponse:
            nonlocal started
            started = time.monotonic()
            return await self._backend.run_commands([command.line], fail_fast=True, timeout=command.timeout)

        (result,) = (await self._once_free(run, deadline, runs_hooks=True)).results
        answers = command.answers(result.output, seconds=time.monotonic() - started)
        if not answers and result.exit_code != 0 and not result.timed_out:
            raise _NoAnswersError(f"the command ended with exit code {result.exit_code}")
        return answers

    async def _once_free[ResultT](
        self, call: Callable[[], Awaitable[ResultT]], deadline: float, *, runs_hooks: bool = False
    ) -> ResultT:
        """What ``call`` returns, tried again until ``deadline`` while the session is busy. Nothing else is tried again,
        and with ``runs_hooks`` an error that leaves open whether the hooks ran counts as if they did."""
        while True:
            try:
                return await call()
            except httpx.HTTPStatusError as error:
                status = error.response.status_code
                if status != httpx.codes.CONFLICT:
                    lost = runs_hooks and error.response.is_server_error
                    raise _NoAnswersError(f"the sandbox answered {status}", may_have_run=lost) from None
                if time.monotonic() + self.RETRY_SECONDS >= deadline:
                    raise _NoAnswersError("the sandbox stayed busy") from None
            except httpx.HTTPError as error:
                lost = runs_hooks and not isinstance(error, httpx.ConnectError | httpx.ConnectTimeout)
                raise _NoAnswersError(type(error).__name__, may_have_run=lost) from None
            await asyncio.sleep(self.RETRY_SECONDS)

    @staticmethod
    def _result(event: HookEvent, call: HookCall, answer: HookAnswer, run_id: str | None) -> HookResult:
        plugin, hook = call.plugin, call.hook
        try:
            result = event.result(answer, hook)
        except HookFailedError as error:
            result = event.failure(hook)
            logger.warning("The %s hook %d of plugin %s failed: %s", hook.event, call.position, plugin.plugin_id, error)
        logger.info(
            "Hook ran: run=%s plugin=%s digest=%s event=%s position=%d exit_code=%s seconds=%.2f outcome=%s",
            run_id,
            plugin.plugin_id,
            plugin.archive_digest,
            hook.event,
            call.position,
            answer.exit_code,
            answer.seconds,
            result.outcome,
        )
        return result
