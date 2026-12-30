"""Puts the run's plugins under ``/workspace/plugins``, and keeps every other plugin out of it."""

from __future__ import annotations

import asyncio
import gzip
import logging
import shlex
import shutil
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from plugins.runs import PLUGINS_PATH
from plugins.storage import PluginArchive

from automation.agent.hooks.command import HOOK_DATA_PATH, HOOK_FILES_PATH
from automation.agent.workspace.session import SandboxAcquisition, clear_path_command

if TYPE_CHECKING:
    from collections.abc import Awaitable, Sequence
    from pathlib import Path

    from plugins.runs import RunPlugin

    from automation.agent.workspace.sandbox_backend import SandboxFileBackend
    from automation.agent.workspace.session import SandboxSession
    from core.sandbox.schemas import RunCommandResult

logger = logging.getLogger("daiv.tools")


class PluginRoots(ABC):
    """The plugin roots of one run's workspace.

    A plugin whose root can't be placed is logged and named in ``unplaced``, and the run goes on without it.
    """

    def __init__(self) -> None:
        self.placed: tuple[RunPlugin, ...] = ()
        self.unplaced: tuple[RunPlugin, ...] = ()

    async def aplace(self, plugins: Sequence[RunPlugin]) -> None:
        """Make the workspace's roots those of ``plugins``, each as installed."""
        try:
            missing = await self._areconcile(plugins)
        except Exception:
            # Safe to continue: the run loads no plugin, so nothing reads a root this left behind.
            logger.exception("Could not bring the workspace's plugin roots in line with the run's plugins")
            self.placed, self.unplaced = (), tuple(plugins)
            return
        placed = await self._aplace_missing(missing)
        self.unplaced = tuple(plugin for plugin in missing if plugin not in placed)
        self.placed = tuple(plugin for plugin in plugins if plugin not in self.unplaced)

    async def _asucceeds(self, plugin: RunPlugin, step: Awaitable[None]) -> bool:
        """Whether ``step`` of placing ``plugin`` went through; a failure is logged."""
        try:
            await step
        except Exception:
            # Safe to continue: the run goes on without this plugin.
            logger.exception("Could not place the plugin %r at %s", plugin.name, plugin.root)
            return False
        return True

    async def _areconcile(self, plugins: Sequence[RunPlugin]) -> Sequence[RunPlugin]:
        """Clear what an earlier run left; return the plugins still to place."""
        return plugins

    @abstractmethod
    async def _aplace_missing(self, plugins: Sequence[RunPlugin]) -> Sequence[RunPlugin]:
        """Place ``plugins``; return those that were placed, having logged why each other one was not."""


class DiskPluginRoots(PluginRoots):
    """The roots of a disk run, unpacked into ``directory``, which the run alone uses and which goes with it."""

    def __init__(self, directory: Path) -> None:
        super().__init__()
        self._directory = directory

    async def _aplace_missing(self, plugins: Sequence[RunPlugin]) -> Sequence[RunPlugin]:
        return [plugin for plugin in plugins if await self._asucceeds(plugin, asyncio.to_thread(self._unpack, plugin))]

    def _unpack(self, plugin: RunPlugin) -> None:
        archive = PluginArchive.load(plugin.archive_digest)
        root = self._directory / plugin.name
        try:
            root.mkdir(parents=True)
            archive.extract(root)
        except BaseException:
            shutil.rmtree(root, ignore_errors=True)
            raise


class SandboxPluginRoots(PluginRoots):
    """The roots of a sandbox run.

    The container keeps each plugin's archive beside the roots. A run that reuses the container deletes every root and
    unpacks them again from the archives that still match their digest, so nothing an earlier run's commands did to
    the files survives, and only new or altered archives are uploaded. The folders where the plugins' hooks keep data
    stay, but only those of ``plugins``; the session empties them for another person.
    """

    ARCHIVES = HOOK_FILES_PATH
    # Well over what the default limits let a plugin unpack to; a larger one is uploaded again for each run.
    MAX_KEPT_BYTES = 64 * 1024 * 1024

    def __init__(self, session: SandboxSession, backend: SandboxFileBackend) -> None:
        super().__init__()
        self._session = session
        self._backend = backend
        self._uploaded: set[str] = set()

    async def _areconcile(self, plugins: Sequence[RunPlugin]) -> Sequence[RunPlugin]:
        if self._session.acquisition is not SandboxAcquisition.WARM:
            return plugins
        cleared, *restored = await self._arun([
            self._clear_command(plugins),
            *(self._restore_command(plugin) for plugin in plugins),
        ])
        if cleared.exit_code != 0:
            raise RuntimeError(f"Clearing the plugin roots failed (exit {cleared.exit_code}): {cleared.output}")
        return [plugin for plugin, result in zip(plugins, restored, strict=True) if result.exit_code != 0]

    async def _aplace_missing(self, plugins: Sequence[RunPlugin]) -> Sequence[RunPlugin]:
        uploaded = [plugin for plugin in plugins if await self._asucceeds(plugin, self._aupload(plugin))]
        return await self._aunpack(uploaded) if uploaded else []

    async def _aupload(self, plugin: RunPlugin) -> None:
        path = self._archive_path(plugin)
        # The sandbox refuses to write a file that exists, and two plugins of the same files share an archive.
        if path in self._uploaded:
            return
        content = await asyncio.to_thread(self._compressed, plugin)
        (upload,) = await self._backend.aupload_files([(path, content)])
        if upload.error:
            raise RuntimeError(f"Uploading {path} failed: {upload.error}")
        self._uploaded.add(path)

    async def _aunpack(self, plugins: Sequence[RunPlugin]) -> Sequence[RunPlugin]:
        """Unpack the uploaded archives of ``plugins`` in one call; return the plugins that unpacked."""
        try:
            unpacks = await self._arun([self._unpack_command(plugin) for plugin in plugins])
            results = list(zip(plugins, unpacks, strict=True))
        except Exception:
            # Safe to continue: the run goes on without these plugins.
            logger.exception("Could not unpack the plugins %s", ", ".join(repr(plugin.name) for plugin in plugins))
            return []
        unpacked = []
        for plugin, result in results:
            if result.exit_code == 0:
                unpacked.append(plugin)
                continue
            logger.error(
                "Could not place the plugin %r at %s: unpacking %s failed (exit %s): %s",
                plugin.name,
                plugin.root,
                self._archive_path(plugin),
                result.exit_code,
                result.output,
            )
        return unpacked

    async def _arun(self, commands: list[str]) -> list[RunCommandResult]:
        """Run ``commands`` in one call, each whether or not the others fail; return a result for each."""
        # No per-command limit: the sandbox skips every command after one that hits it. The request's own
        # timeout still bounds the call.
        response = await self._backend.run_commands(commands, fail_fast=False, timeout=0)
        return response.results

    @staticmethod
    def _compressed(plugin: RunPlugin) -> bytes:
        return gzip.compress(PluginArchive.load(plugin.archive_digest).content, mtime=0)

    @classmethod
    def _archive_path(cls, plugin: RunPlugin) -> str:
        return f"{cls.ARCHIVES}/{plugin.archive_digest}.tar.gz"

    @classmethod
    def _clear_command(cls, plugins: Sequence[RunPlugin]) -> str:
        """Deletes every root, every archive but those of ``plugins``, and the hook data this run may not find. A
        directory a command replaced with a link is unlinked, never followed."""
        kept = " ".join(f"! -name {shlex.quote(f'{plugin.archive_digest}.tar.gz')}" for plugin in plugins)
        return (
            f"{clear_path_command(PLUGINS_PATH)} || exit 1; "
            f"if [ -L {cls.ARCHIVES} ] || [ ! -d {cls.ARCHIVES} ]; then rm -rf {cls.ARCHIVES}; exit; fi; "
            f"chmod -R u+rwX {cls.ARCHIVES}; "
            f"find {cls.ARCHIVES} -mindepth 1 -maxdepth 1 ! -name data {kept} -exec rm -rf {{}} + || exit 1; "
            f"{cls._clear_data_command(plugins)}"
        )

    @staticmethod
    def _clear_data_command(plugins: Sequence[RunPlugin]) -> str:
        if not plugins:
            return f"rm -rf {HOOK_DATA_PATH}"
        others = " ".join(f"! -name {plugin.plugin_id}" for plugin in plugins)
        return (
            f"if [ -L {HOOK_DATA_PATH} ] || [ ! -d {HOOK_DATA_PATH} ]; then rm -rf {HOOK_DATA_PATH}; else "
            f"find {HOOK_DATA_PATH} -mindepth 1 -maxdepth 1 \\( ! -type d -o {others} \\) -exec rm -rf {{}} +; fi"
        )

    @classmethod
    def _restore_command(cls, plugin: RunPlugin) -> str:
        """Unpacks the archive the container kept; on an altered or missing one, removes it and fails. It reads no more
        than ``MAX_KEPT_BYTES``, since a command may have left a gzip bomb there."""
        path = cls._archive_path(plugin)
        digest = f"gzip -dc {path} | head -c {cls.MAX_KEPT_BYTES} | sha384sum | cut -c1-96"
        return (
            f'if [ -n "$(find {path} -type f -size -{cls.MAX_KEPT_BYTES}c)" ] && '
            f'[ "$({digest})" = {plugin.archive_digest} ]; '
            f"then {cls._unpack_command(plugin)}; else rm -rf {path}; exit 1; fi"
        )

    @classmethod
    def _unpack_command(cls, plugin: RunPlugin) -> str:
        root = shlex.quote(plugin.root)
        return (
            f"mkdir -p {root} && gzip -dc {cls._archive_path(plugin)} | tar -xmf - -C {root} "
            f"|| {{ rm -rf {root}; exit 1; }}"
        )
