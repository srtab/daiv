from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, NamedTuple

import httpx
from plugins.conf import settings
from plugins.hooks import HookMatcher

from automation.agent.hooks.answers import HookAnswer, HookFailedError, HookResult
from automation.agent.hooks.command import HookCall, HookCommand
from automation.agent.hooks.texts import HookText, HookTexts

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Sequence

    from plugins.runs import RunPlugin

    from automation.agent.hooks.events import HookEvent
    from automation.agent.hooks.replies import Stop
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
    """A hook of ``plugin`` that keeps the message from the agent, and the hook's reason."""

    plugin: RunPlugin
    stop: Stop
    reason: str


class HookOutcome(NamedTuple):
    """What the hooks of an event came to: their text, the plugins that were asked, and the hooks that stopped the
    message, in order. A plugin that wasn't asked has hooks that never started."""

    texts: list[HookText]
    asked: list[RunPlugin]
    stops: tuple[PluginStop, ...] = ()

    @property
    def blocks(self) -> tuple[PluginStop, ...]:
        return tuple(stop for stop in self.stops if stop.stop.is_block)

    @property
    def decisive(self) -> PluginStop | None:
        """The stop the reply names: a block before an ended turn, and the first of each."""
        return next(iter((*self.blocks, *self.stops)), None)


class HookRunner:
    """Runs the hooks of plugins in the run's sandbox, those of one event in one command."""

    BUSY_SECONDS = 60
    RETRY_SECONDS = 1

    def __init__(self, backend: SandboxFileBackend) -> None:
        self._backend = backend

    async def arun(self, event: HookEvent, plugins: Sequence[RunPlugin], *, run_id: str | None) -> HookOutcome:
        """Run the hooks of ``plugins`` that match ``event``. Never raises for a hook or a sandbox that failed.

        Args:
            event: What happened.
            plugins: The plugins to ask, whose roots are in place.
            run_id: The run, for the log.
        """
        calls = await asyncio.to_thread(self._calls, event, plugins)
        if not calls:
            return HookOutcome([], list(plugins))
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
            results = [
                self._result(event, call, answers.get(number, HookAnswer()), run_id)
                for number, call in enumerate(calls)
            ]
        texts = [
            HookText(
                plugin_id=call.plugin.plugin_id,
                plugin=call.plugin.name,
                digest=call.plugin.archive_digest,
                source=str(event.source),
                text=result.text,
            )
            for call, result in zip(calls, results, strict=True)
            if result.text
        ]
        stops = tuple(
            PluginStop(call.plugin, result.stop, result.reason)
            for call, result in zip(calls, results, strict=True)
            if result.stop is not None
        )
        return HookOutcome(HookTexts.cut(texts), list(plugins), stops)

    @classmethod
    def _calls(cls, event: HookEvent, plugins: Iterable[RunPlugin]) -> list[HookCall]:
        return [
            HookCall(plugin, hook, position, event.limit(hook.timeout))
            for plugin in plugins
            for position, hook in enumerate(plugin.manifest.hooks[: settings.MAX_HOOKS], start=1)
            if hook.event == event.name and HookMatcher(hook.matcher).matches(event.source)
        ]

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
