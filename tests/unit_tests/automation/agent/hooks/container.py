from __future__ import annotations

import asyncio
import os
import signal
import subprocess  # noqa: S404
import tempfile
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import httpx
from deepagents.backends.protocol import FileUploadResponse
from plugins.hooks import SESSION_START
from plugins.runs import RunPlugin
from plugins.user_config import UserConfig

from core.sandbox.schemas import RunCommandResult, RunCommandsResponse
from tests.unit_tests.plugins.helpers import plugin_json, read

if TYPE_CHECKING:
    from pathlib import Path


def hook_plugin(name: str = "demo", *hooks: dict[str, Any] | str, plugin_id: int = 1, **config: Any) -> RunPlugin:
    """A run's plugin with a ``SessionStart`` hook for each of ``hooks``: a shell command, or a handler's fields with an
    optional ``matcher``. ``config`` is its ``options`` and their ``values``."""
    handlers = [{"command": hook} if isinstance(hook, str) else dict(hook) for hook in hooks]
    groups = [{"matcher": hook.pop("matcher", ""), "hooks": [{"type": "command", **hook}]} for hook in handlers]
    options = config.get("options", {})
    manifest = read(plugin_json(name=name, userConfig=options, hooks={SESSION_START: groups}))
    return replace(
        RunPlugin(manifest.name, "a" * 96, manifest),
        plugin_id=plugin_id,
        config=UserConfig(manifest.options, config.get("values", {})),
    )


def status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://sandbox.test")
    return httpx.HTTPStatusError(str(status), request=request, response=httpx.Response(status))


class HookContainer:
    """The files and the shell of a sandbox, in ``workspace`` in place of ``/workspace``.

    ``busy`` is how many calls are refused first because the session is busy; ``error`` is raised by every command.
    """

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.uploads: list[tuple[str, bytes]] = []
        self.commands: list[str] = []
        self.busy = 0
        self.error: Exception | None = None
        self.timeout: float | None = None
        (workspace / "repo").mkdir(parents=True, exist_ok=True)

    def _refuse_when_busy(self) -> None:
        if self.busy > 0:
            self.busy -= 1
            raise status_error(409)

    def _moved(self, text: str) -> str:
        return text.replace("/workspace", str(self.workspace))

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        self._refuse_when_busy()
        for path, content in files:
            self.uploads.append((path, content))
            target = self.workspace / path.removeprefix("/workspace/")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self._moved(content.decode()).encode() if path.endswith(".sh") else content)
        return [FileUploadResponse(path=path) for path, _ in files]

    async def run_commands(self, commands: list[str], *, fail_fast: bool, timeout: int) -> RunCommandsResponse:
        self._refuse_when_busy()
        if self.error is not None:
            raise self.error
        self.commands += commands
        (command,) = commands
        return RunCommandsResponse(results=[await asyncio.to_thread(self._run, command, self.timeout or timeout)])

    def _run(self, command: str, timeout: float) -> RunCommandResult:
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(  # noqa: S603
                ["/bin/sh", "-c", self._moved(command)],
                stdout=output,
                stderr=subprocess.STDOUT,
                env={"PATH": os.environ["PATH"]},
                start_new_session=True,
            )
            try:
                exit_code, timed_out = process.wait(timeout), False
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                exit_code, timed_out = 124, True
            output.seek(0)
            printed = output.read().decode(errors="replace")
        return RunCommandResult(command=command, output=printed, exit_code=exit_code, timed_out=timed_out)
