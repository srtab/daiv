from __future__ import annotations

import logging
from time import monotonic
from typing import TYPE_CHECKING

from asgiref.sync import sync_to_async
from deepagents.backends.composite import CompositeBackend

from automation.agent.constants import REPO_PATH, WORKSPACE_PATH
from automation.agent.hooks.runner import HookRunner
from automation.agent.setup_progress import SetupStep
from automation.agent.workspace.backends import PLUGIN_ROOTS_READ_ONLY
from automation.agent.workspace.git_manager import GitManager
from automation.agent.workspace.git_runners import SandboxGitRunner
from automation.agent.workspace.plugin_roots import SandboxPluginRoots
from automation.agent.workspace.repo_view import RepoWorkspace
from automation.agent.workspace.sandbox_backend import SandboxFileBackend
from core.sandbox.capabilities import SandboxCapabilityProbe

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deepagents.backends.protocol import FileDownloadResponse
    from plugins.runs import RunPlugin
    from skills.bundle import SkillBundle

    from automation.agent.context import RepoHandle
    from automation.agent.workspace.base import PublishWorkspace
    from automation.agent.workspace.browser import SandboxBrowser
    from automation.agent.workspace.session import SandboxSession
    from core.site_settings import SiteSnapshot

logger = logging.getLogger("daiv.tools")

CREDENTIAL_REFRESH_WINDOW_SECONDS = 60


class SandboxWorkspace:
    """A sandbox run's workspace: the file tools, the ``bash`` tool and git all reach the container ``session`` holds,
    through one ``SandboxFileBackend``.

    Acquiring the session places the run's skills. Bash reaches the whole container, so the file tools are fenced off
    the plugin roots alone: a skill reads as its plugin's author wrote it unless a command changes it.
    """

    fs_permissions = PLUGIN_ROOTS_READ_ONLY
    repo_path = REPO_PATH

    def __init__(self, session: SandboxSession) -> None:
        self.session = session
        self._refreshed_at: float | None = None
        self.bash = SandboxFileBackend(session)
        # A composite only so the offloading middlewares get an ``artifacts_root`` under /workspace: a bare backend
        # defaults to "/", and the sandbox rejects evictions written there.
        self.backend = CompositeBackend(default=self.bash, routes={}, artifacts_root=WORKSPACE_PATH)
        self.git = GitManager(SandboxGitRunner(self.bash))
        self.plugins = SandboxPluginRoots(session, self.bash)
        self.hooks = HookRunner(self.bash, self._name_in_setup)
        self.browser: SandboxBrowser | None = None

    async def _name_in_setup(self, plugin: RunPlugin) -> None:
        await self.session.progress.add_missing(SetupStep.HOOKS, [plugin.name])

    @property
    def is_ready(self) -> bool:
        return self.session.is_acquired

    async def aresolve_browser(self, site: SiteSnapshot) -> None:
        """The capability is asked last, so only a run that wants the browser waits for the service. A failure to ask
        leaves the run without a browser rather than failing it."""
        if not (site.sandbox_browser_enabled and self.session.spec.browser and self.is_ready):
            return
        capabilities = await SandboxCapabilityProbe().aget(self.session.client)
        if capabilities is None or not capabilities.browser:
            return
        # Imported here so Stagehand loads only in processes that run a browser.
        from automation.agent.workspace.browser import SandboxBrowser

        self.browser = SandboxBrowser(
            self.session,
            self.session.client,
            memory_bytes=site.sandbox_browser_memory_bytes,
            cpus=site.sandbox_browser_cpus,
        )

    async def aplace_plugins(self, plugins: Sequence[RunPlugin]) -> None:
        if self.is_ready:
            await self.plugins.aplace(plugins)

    @property
    def skills(self) -> SkillBundle:
        return self.session.skills

    @property
    def skills_provisioning_errors(self) -> list[str]:
        return self.skills.warnings

    async def aplace_skills(self) -> None:
        return None

    async def authenticated_git(self) -> GitManager:
        """Re-mint the git-platform tokens onto the container, unless a refresh in the last
        ``CREDENTIAL_REFRESH_WINDOW_SECONDS`` already did, then hand back ``git``.

        Refreshing before the publish's first network command, rather than after a failed one, keeps this independent of
        git's auth-error wording. Best-effort: the mint and the proxy update raise a spread of platform and transport
        errors, and any of them only means the publish goes on with the turn-start token, so it is logged, not raised.
        An unacquired session is a caller bug, so that one is raised.
        """
        await self._refresh_credential()
        return self.git

    async def _refresh_credential(self) -> None:
        if not self.is_ready:
            raise RuntimeError("Cannot authenticate git before the sandbox session is acquired")
        if self._refreshed_at is not None and monotonic() - self._refreshed_at < CREDENTIAL_REFRESH_WINDOW_SECONDS:
            return
        try:
            if await self.session.refresh_credential():
                logger.info("Refreshed the sandbox egress token of session %s before publish", self.session.session_id)
            self._refreshed_at = monotonic()
        except Exception:
            logger.exception(
                "Could not refresh the sandbox egress token of session %s before publish; proceeding with the "
                "turn-start token",
                self.session.session_id,
            )

    def for_repo(self, handle: RepoHandle) -> PublishWorkspace:
        """A submodule's repository gets its egress credential just before its publish: the turn ran without one."""
        path = handle.workspace_path
        git = GitManager(SandboxGitRunner(self.bash, repo_path=path))

        async def authenticate() -> GitManager:
            if handle.submodule is not None:
                await self.session.aadd_repository(
                    handle.repository,
                    lambda: sync_to_async(handle.client.get_git_egress_credential)(handle.repository, scoped_only=True),
                )
            else:
                await self._refresh_credential()
            return git

        return RepoWorkspace(self.backend, path, authenticate)

    async def download_file(self, path: str, *, max_bytes: int) -> FileDownloadResponse:
        (response,) = await self.bash.adownload_files([path], max_bytes=max_bytes)
        return response
