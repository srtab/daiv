from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from asgiref.sync import sync_to_async
from skills.bundle import SkillBundle

from automation.agent.constants import REPO_PATH
from automation.agent.workspace.backends import WORKSPACE_FENCE_PERMISSIONS, build_disk_workspace_backend
from automation.agent.workspace.git_manager import GitManager
from automation.agent.workspace.git_runners import LocalGitRunner
from automation.agent.workspace.plugin_roots import DiskPluginRoots
from automation.agent.workspace.repo_view import RepoWorkspace

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deepagents.backends.protocol import FileDownloadResponse
    from plugins.runs import RunPlugin

    from automation.agent.context import RepoHandle, RuntimeCtx
    from automation.agent.workspace.base import PublishWorkspace
    from core.site_settings import SiteSnapshot


class DiskWorkspace:
    """A disk-backed run's workspace: the worker's clone as ``/workspace/repo``, the run's skills as
    ``/workspace/skills``, its plugins as ``/workspace/plugins`` and a per-run scratch dir for the rest, all
    reached through the file tools, since the run has no shell.

    The fence keeps those tools inside the four subtrees. Git runs as a subprocess over the clone.
    """

    bash = None
    session = None
    browser = None
    hooks = None
    fs_permissions = WORKSPACE_FENCE_PERMISSIONS
    is_ready = True
    repo_path = REPO_PATH

    def __init__(self, ctx: RuntimeCtx) -> None:
        self._ctx = ctx
        clone_dir = Path(ctx.gitrepo.working_dir)
        plugins_dir = clone_dir.parent / "plugins"
        self._skills_dir = clone_dir.parent / "skills"
        self.skills = SkillBundle(ctx.skills)
        self.plugins = DiskPluginRoots(plugins_dir)
        self.backend = build_disk_workspace_backend(
            clone_dir,
            skills_dir=self._skills_dir,
            plugins_dir=plugins_dir,
            extra_clones={h.workspace_path: Path(h.gitrepo.working_dir) for h in ctx.extra_repos},
        )
        self.git = GitManager(LocalGitRunner(ctx.gitrepo))

    async def aresolve_browser(self, site: SiteSnapshot) -> None:
        return None

    @property
    def skills_provisioning_errors(self) -> list[str]:
        return self.skills.warnings

    async def aplace_skills(self) -> None:
        await asyncio.to_thread(self.skills.extract, self._skills_dir)

    async def aplace_plugins(self, plugins: Sequence[RunPlugin]) -> None:
        await self.plugins.aplace(plugins)

    async def authenticated_git(self) -> GitManager:
        """A manager over the clone that overlays a credential env minted now: the clone's ``.git/config`` holds
        none."""
        auth_env = await sync_to_async(self._ctx.repo.client.get_git_auth_env)(self._ctx.repository)
        return GitManager(LocalGitRunner(self._ctx.gitrepo, auth_env=auth_env))

    async def download_file(self, path: str, *, max_bytes: int) -> FileDownloadResponse:
        (response,) = await self.backend.adownload_files([path])
        return response

    def for_repo(self, handle: RepoHandle) -> PublishWorkspace:
        """A submodule's publish gets a credential minted for its repository alone."""

        async def authenticate() -> GitManager:
            if handle.submodule is not None:
                auth_env = await sync_to_async(handle.client.get_git_auth_env)(handle.repository, scoped_only=True)
            else:
                auth_env = await sync_to_async(handle.client.get_git_auth_env)(handle.repository)
            return GitManager(LocalGitRunner(handle.gitrepo, auth_env=auth_env))

        return RepoWorkspace(self.backend, handle.workspace_path, authenticate)
