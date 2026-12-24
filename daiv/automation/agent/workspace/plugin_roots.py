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

from automation.agent.constants import WORKSPACE_PATH
from automation.agent.workspace.session import SandboxAcquisition

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from plugins.runs import RunPlugin

    from automation.agent.workspace.sandbox_backend import SandboxFileBackend
    from automation.agent.workspace.session import SandboxSession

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
        failed = [plugin for plugin in missing if not await self._aplaced(plugin)]
        self.placed = tuple(plugin for plugin in plugins if plugin not in failed)
        self.unplaced = tuple(failed)

    async def _aplaced(self, plugin: RunPlugin) -> bool:
        try:
            await self._aplace_one(plugin)
        except Exception:
            # Safe to continue: the run goes on without this plugin.
            logger.exception("Could not place the plugin %r at %s", plugin.name, plugin.root)
            return False
        return True

    async def _areconcile(self, plugins: Sequence[RunPlugin]) -> Sequence[RunPlugin]:
        """Clear what an earlier run left; return the plugins still to place."""
        return plugins

    @abstractmethod
    async def _aplace_one(self, plugin: RunPlugin) -> None: ...


class DiskPluginRoots(PluginRoots):
    """The roots of a disk run, unpacked into ``directory``, which the run alone uses and which goes with it."""

    def __init__(self, directory: Path) -> None:
        super().__init__()
        self._directory = directory

    async def _aplace_one(self, plugin: RunPlugin) -> None:
        await asyncio.to_thread(self._unpack, plugin)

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
    the files survives, and only new or altered archives are uploaded.
    """

    ARCHIVES = f"{WORKSPACE_PATH}/.plugins"

    def __init__(self, session: SandboxSession, backend: SandboxFileBackend) -> None:
        super().__init__()
        self._session = session
        self._backend = backend
        self._uploaded: set[str] = set()

    async def _areconcile(self, plugins: Sequence[RunPlugin]) -> Sequence[RunPlugin]:
        if self._session.acquisition is not SandboxAcquisition.WARM:
            return plugins
        response = await self._backend.run_commands(
            [self._clear_command(plugins), *(self._restore_command(plugin) for plugin in plugins)], fail_fast=False
        )
        cleared, *restored = response.results
        if cleared.exit_code != 0:
            raise RuntimeError(f"Clearing the plugin roots failed (exit {cleared.exit_code}): {cleared.output}")
        return [plugin for plugin, result in zip(plugins, restored, strict=True) if result.exit_code != 0]

    async def _aplace_one(self, plugin: RunPlugin) -> None:
        path = self._archive_path(plugin)
        # The sandbox refuses to write a file that exists, and two plugins of the same files share an archive.
        if path not in self._uploaded:
            content = await asyncio.to_thread(self._compressed, plugin)
            (upload,) = await self._backend.aupload_files([(path, content)])
            if upload.error:
                raise RuntimeError(f"Uploading {path} failed: {upload.error}")
            self._uploaded.add(path)
        response = await self._backend.run_commands([self._unpack_command(plugin)], fail_fast=True)
        (unpacked,) = response.results
        if unpacked.exit_code != 0:
            raise RuntimeError(f"Unpacking {path} failed (exit {unpacked.exit_code}): {unpacked.output}")

    @staticmethod
    def _compressed(plugin: RunPlugin) -> bytes:
        return gzip.compress(PluginArchive.load(plugin.archive_digest).content, mtime=0)

    @classmethod
    def _archive_path(cls, plugin: RunPlugin) -> str:
        return f"{cls.ARCHIVES}/{plugin.archive_digest}.tar.gz"

    @classmethod
    def _clear_command(cls, plugins: Sequence[RunPlugin]) -> str:
        """Deletes every root, and every archive but those of ``plugins``. A directory a command replaced with a link
        is unlinked, never followed."""
        kept = " ".join(f"! -name {shlex.quote(f'{plugin.archive_digest}.tar.gz')}" for plugin in plugins)
        return (
            f"[ -L {PLUGINS_PATH} ] || [ ! -d {PLUGINS_PATH} ] || chmod -R u+rwX {PLUGINS_PATH}; "
            f"rm -rf {PLUGINS_PATH} || exit 1; "
            f"if [ -L {cls.ARCHIVES} ] || [ ! -d {cls.ARCHIVES} ]; then rm -rf {cls.ARCHIVES}; exit; fi; "
            f"chmod -R u+rwX {cls.ARCHIVES}; "
            f"find {cls.ARCHIVES} -mindepth 1 -maxdepth 1 {kept} -exec rm -rf {{}} +"
        )

    @classmethod
    def _restore_command(cls, plugin: RunPlugin) -> str:
        """Unpacks the archive the container kept; on an altered or missing one, removes it and fails."""
        path = cls._archive_path(plugin)
        return (
            f"if [ -f {path} ] && [ ! -L {path} ] && "
            f'[ "$(gzip -dc {path} | sha384sum | cut -c1-96)" = {plugin.archive_digest} ]; '
            f"then {cls._unpack_command(plugin)}; else rm -rf {path}; exit 1; fi"
        )

    @classmethod
    def _unpack_command(cls, plugin: RunPlugin) -> str:
        root = shlex.quote(plugin.root)
        return (
            f"mkdir -p {root} && gzip -dc {cls._archive_path(plugin)} | tar -xmf - -C {root} "
            f"|| {{ rm -rf {root}; exit 1; }}"
        )
