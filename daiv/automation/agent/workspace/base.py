"""What a run's agent works in: its files, its git and, on a sandbox run, its shell.

The run executor builds one workspace per run, a ``disk.DiskWorkspace`` over the worker's clone or a
``sandbox.SandboxWorkspace`` over the run's sandbox session, and ``create_daiv_agent`` hands it to every part of the
agent whose behaviour depends on which one it is. Those parts ask the workspace, so none of them branches on the mode.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deepagents.backends.protocol import BackendProtocol, FileDownloadResponse
    from deepagents.middleware.filesystem import FilesystemPermission
    from plugins.runs import RunPlugin
    from skills.bundle import SkillBundle

    from automation.agent.context import RepoHandle
    from automation.agent.hooks.runner import HookRunner
    from automation.agent.workspace.browser import SandboxBrowser
    from automation.agent.workspace.git_manager import GitManager
    from automation.agent.workspace.plugin_roots import PluginRoots
    from automation.agent.workspace.sandbox_backend import SandboxFileBackend
    from automation.agent.workspace.session import SandboxSession
    from core.site_settings import SiteSnapshot


class PublishWorkspace(Protocol):
    """What a publish reaches: the run's files, and git in the repository it publishes."""

    @property
    def backend(self) -> BackendProtocol:
        """The ``/workspace`` namespace the file tools, the skills and the subagents read and write."""
        ...

    @property
    def repo_path(self) -> str:
        """Where, in ``/workspace``, the repository ``git`` reaches sits."""
        ...

    async def authenticated_git(self) -> GitManager:
        """``git``, with a git-platform credential minted now for a publish's network commands (ls-remote, fetch,
        push), so a turn that outlived its turn-start token still pushes."""
        ...


class Workspace(PublishWorkspace, Protocol):
    @property
    def git(self) -> GitManager:
        """Git in the repository the agent changes, for commands that need no platform credential."""
        ...

    @property
    def bash(self) -> SandboxFileBackend | None:
        """Runs the ``bash`` tool's commands; ``None`` when the run has no shell, so the agent gets no ``bash`` tool."""
        ...

    @property
    def session(self) -> SandboxSession | None:
        """The sandbox session the run executor acquires and releases; ``None`` on disk."""
        ...

    @property
    def browser(self) -> SandboxBrowser | None:
        """The run's headless browser; ``None`` unless ``aresolve_browser`` gave it one, so the agent gets no browser
        tools."""
        ...

    @property
    def fs_permissions(self) -> list[FilesystemPermission] | None:
        """The file tools' rules for the main agent and its subagents (the explore subagent adds read-only on top);
        ``None`` leaves them unfenced. Both kinds refuse writes under ``/workspace/plugins``."""
        ...

    @property
    def skills(self) -> SkillBundle:
        """The run's skills. Once the workspace is ready and ``aplace_skills`` ran, ``/workspace/skills`` holds them and
        nothing else, and the bundle's ``text`` tells their text apart."""
        ...

    @property
    def skills_provisioning_errors(self) -> Sequence[str]:
        """What was left out of the run's skills, worded for the agent; ``SkillsMiddleware`` reports them."""
        ...

    @property
    def plugins(self) -> PluginRoots:
        """The roots of the run's plugins under ``/workspace/plugins``; empty until ``aplace_plugins``."""
        ...

    @property
    def hooks(self) -> HookRunner | None:
        """Runs the plugins' hooks; ``None`` when the run has no sandbox, so none of them run."""
        ...

    @property
    def is_ready(self) -> bool:
        """Whether the files and git can be reached yet: always on disk; on a sandbox, once its session is acquired,
        which a turn that skips the sandbox (``skips_sandbox``) or a failed acquisition never gets to."""
        ...

    async def aresolve_browser(self, site: SiteSnapshot) -> None:
        """Decide, once per run, whether the run has a browser: on a sandbox, when the site switch and the
        environment's Browser field are on, the session is acquired, and the sandbox service can run one."""
        ...

    async def aplace_skills(self) -> None:
        """Put the run's skills in place where acquiring the sandbox session didn't, before the agent is built."""
        ...

    async def aplace_plugins(self, plugins: Sequence[RunPlugin]) -> None:
        """Make the run's plugin roots those of ``plugins``, once the files can be reached; does nothing before
        (``is_ready``). A plugin that can't be placed is in ``plugins.unplaced``, and never fails the run."""
        ...

    async def download_file(self, path: str, *, max_bytes: int) -> FileDownloadResponse:
        """Read one ``/workspace`` file to copy it out of the run. A sandbox refuses a file over ``max_bytes`` with
        ``DOWNLOAD_TOO_LARGE`` before it crosses the wire; a disk read is local and returns the file whole, leaving the
        limit to the caller."""
        ...

    def for_repo(self, handle: RepoHandle) -> PublishWorkspace:
        """What a publish or a fast-forward of ``handle``, one of the run's repositories or a submodule, reaches: the
        run's files, and git in ``handle``'s checkout."""
        ...
