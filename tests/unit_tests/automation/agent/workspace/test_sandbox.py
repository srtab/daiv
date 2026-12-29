import logging
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from deepagents.backends.composite import CompositeBackend
from plugins.manifest import Manifest
from plugins.runs import RunPlugin
from skills.bundle import SkillBundle

from automation.agent.constants import WORKSPACE_PATH
from automation.agent.workspace.backends import PLUGIN_ROOTS_READ_ONLY
from automation.agent.workspace.browser import SandboxBrowser
from automation.agent.workspace.git_runners import SandboxGitRunner
from automation.agent.workspace.sandbox import SandboxWorkspace
from automation.agent.workspace.sandbox_backend import DOWNLOAD_TOO_LARGE, SandboxFileBackend
from automation.agent.workspace.session import SandboxSession
from core.sandbox.capabilities import NO_BROWSER_MESSAGE
from core.sandbox.schemas import (
    RunCommandResult,
    RunCommandsResponse,
    SandboxCapabilities,
    SandboxNodeStatus,
    SandboxVersion,
)
from tests.unit_tests.conftest import FakeSandboxClient, acquired_session, folder_catalog, sandbox_spec, site_snapshot


def test_the_files_the_shell_and_git_all_reach_the_one_session():
    """B6's premise: one ``SandboxFileBackend`` over the run's session backs the file tools, the ``bash`` tool and git,
    so the agent, its subagents and the publisher all work in the same container."""
    session = SandboxSession(FakeSandboxClient.opened(), sandbox_spec())
    workspace = SandboxWorkspace(session)

    assert workspace.session is session
    assert isinstance(workspace.bash, SandboxFileBackend)
    assert isinstance(workspace.backend, CompositeBackend)
    assert (workspace.backend.default, workspace.backend.routes) == (workspace.bash, {})
    assert workspace.backend.artifacts_root == WORKSPACE_PATH
    assert workspace.git._runner == SandboxGitRunner(workspace.bash)


def test_a_sandbox_workspace_is_fenced_off_the_plugins_alone_and_has_its_sessions_skills():
    workspace = SandboxWorkspace(SandboxSession(FakeSandboxClient.opened(), sandbox_spec()))

    assert workspace.fs_permissions is PLUGIN_ROOTS_READ_ONLY
    assert workspace.skills is workspace.session.skills


async def test_it_tells_which_skills_its_run_goes_without(tmp_path):
    (tmp_path / "broken").mkdir()
    client = FakeSandboxClient.opened()
    session = SandboxSession(client, sandbox_spec())
    workspace = SandboxWorkspace(session)

    await session.acquire(
        prior_id=client.add_running_session("sess-1"),
        prior_fingerprint=None,
        seed=AsyncMock(),
        skills=SkillBundle(folder_catalog(tmp_path)),
    )

    assert workspace.skills_provisioning_errors == ["Cannot load skill 'broken': no readable SKILL.md"]


async def test_it_is_ready_once_its_session_is_acquired():
    client = FakeSandboxClient.opened()
    session_id = client.add_running_session("sess-1")
    session = SandboxSession(client, sandbox_spec())
    workspace = SandboxWorkspace(session)

    assert workspace.is_ready is False
    await session.acquire(prior_id=session_id, prior_fingerprint=None, seed=AsyncMock())
    assert workspace.is_ready is True


async def test_authenticated_git_refreshes_the_credential_before_handing_back_git():
    """B8: the publish's network git runs with a token re-minted onto the container first."""
    session = acquired_session(FakeSandboxClient.opened())
    session.refresh_credential = AsyncMock(return_value=True)
    workspace = SandboxWorkspace(session)

    assert await workspace.authenticated_git() is workspace.git
    session.refresh_credential.assert_awaited_once_with()


async def test_publishes_close_together_share_one_credential_refresh():
    session = acquired_session(FakeSandboxClient.opened())
    session.refresh_credential = AsyncMock(return_value=True)
    workspace = SandboxWorkspace(session)

    await workspace.for_repo(MagicMock(submodule=None)).authenticated_git()
    await workspace.authenticated_git()

    session.refresh_credential.assert_awaited_once_with()


async def test_a_failed_refresh_is_retried_by_the_next_publish():
    session = acquired_session(FakeSandboxClient.opened())
    session.refresh_credential = AsyncMock(side_effect=[httpx.ConnectError("down"), True])
    workspace = SandboxWorkspace(session)

    await workspace.authenticated_git()
    await workspace.authenticated_git()

    assert session.refresh_credential.await_count == 2


async def test_authenticated_git_refuses_an_unacquired_session():
    session = SandboxSession(FakeSandboxClient.opened(), sandbox_spec())
    session.refresh_credential = AsyncMock()

    with pytest.raises(RuntimeError, match="before the sandbox session is acquired"):
        await SandboxWorkspace(session).authenticated_git()

    session.refresh_credential.assert_not_awaited()


@pytest.mark.parametrize(
    "error", [RuntimeError("mint failed"), httpx.ConnectError("down")], ids=["failed-mint", "failed-delivery"]
)
async def test_a_failed_refresh_still_hands_back_git(error, caplog):
    """B8: a failed re-mint or delivery is exception-logged, and the publish goes on with the turn-start token."""
    session = acquired_session(FakeSandboxClient.opened())
    session.refresh_credential = AsyncMock(side_effect=error)
    workspace = SandboxWorkspace(session)

    with caplog.at_level("ERROR", logger="daiv.tools"):
        assert await workspace.authenticated_git() is workspace.git

    assert "Could not refresh the sandbox egress token" in caplog.text


async def test_a_sandbox_download_is_capped_inside_the_container():
    """An oversized file is refused in the sandbox, so it never crosses the wire."""
    client = AsyncMock()
    client.run_commands.return_value = RunCommandsResponse(
        results=[RunCommandResult(command="download", output="", exit_code=6)]
    )
    workspace = SandboxWorkspace(acquired_session(client, "sid"))

    response = await workspace.download_file("/workspace/tmp/huge.log", max_bytes=1234)

    (command,) = client.run_commands.call_args.args[1].commands
    assert "-gt 1234 ]" in command
    assert response.error == DOWNLOAD_TOO_LARGE


def test_a_sandbox_workspace_sits_at_the_main_repo_path():
    assert SandboxWorkspace(SandboxSession(FakeSandboxClient.opened(), sandbox_spec())).repo_path == "/workspace/repo"


async def test_for_repo_sibling_refreshes_credentials_then_returns_its_git():
    session = acquired_session(FakeSandboxClient.opened())
    session.refresh_credential = AsyncMock(return_value=True)
    workspace = SandboxWorkspace(session)

    handle = MagicMock(submodule=None, workspace_path="/workspace/repos/g/mod")
    handle.repository.slug = "g/mod"

    view = workspace.for_repo(handle)
    session.refresh_credential.assert_not_awaited()
    git = await view.authenticated_git()

    session.refresh_credential.assert_awaited_once_with()
    assert view.repo_path == "/workspace/repos/g/mod"
    assert git._runner == SandboxGitRunner(workspace.bash, repo_path="/workspace/repos/g/mod")
    assert view.backend is workspace.backend


def _browser_workspace(*, field: bool = True, capability: bool = True, acquired: bool = True) -> SandboxWorkspace:
    client = FakeSandboxClient.opened()
    client.capabilities = SandboxCapabilities(browser=capability)
    spec = sandbox_spec(browser=field)
    session = acquired_session(client, spec=spec) if acquired else SandboxSession(client, spec)
    return SandboxWorkspace(session)


async def test_a_run_gets_the_browser_when_the_switch_the_field_and_the_service_all_allow_it():
    workspace = _browser_workspace()

    await workspace.aresolve_browser(
        site_snapshot(sandbox_browser_enabled=True, sandbox_browser_memory_bytes=512 * 2**20, sandbox_browser_cpus=0.5)
    )

    assert isinstance(workspace.browser, SandboxBrowser)
    assert workspace.browser.state == "idle"
    assert workspace.browser.limits == (512 * 2**20, 0.5)
    assert workspace.browser.session is workspace.session


async def test_an_old_or_degraded_sandbox_still_gives_the_run_its_browser():
    workspace = _browser_workspace()
    client = workspace.session.client
    client.version = SandboxVersion(version="v0.6.1")
    client.node_status = SandboxNodeStatus(runtime="runc", clock_warning="clocksource is hpet")

    await workspace.aresolve_browser(site_snapshot(sandbox_browser_enabled=True))

    assert isinstance(workspace.browser, SandboxBrowser)


async def test_the_site_switch_off_keeps_the_browser_away_from_an_environment_that_turns_it_on():
    workspace = _browser_workspace()

    await workspace.aresolve_browser(site_snapshot(sandbox_browser_enabled=False))

    assert workspace.browser is None
    assert workspace.session.client.calls_to("get_capabilities") == []


async def test_an_environment_with_the_browser_off_gets_none():
    workspace = _browser_workspace(field=False)

    await workspace.aresolve_browser(site_snapshot(sandbox_browser_enabled=True))

    assert workspace.browser is None
    assert workspace.session.client.calls_to("get_capabilities") == []


async def test_a_run_that_skipped_the_sandbox_gets_no_browser():
    workspace = _browser_workspace(acquired=False)

    await workspace.aresolve_browser(site_snapshot(sandbox_browser_enabled=True))

    assert workspace.browser is None


async def test_a_service_that_cannot_be_asked_gives_no_browser():
    workspace = _browser_workspace()
    workspace.session.client.fail("get_capabilities", status=None)

    await workspace.aresolve_browser(site_snapshot(sandbox_browser_enabled=True))

    assert workspace.browser is None


async def test_a_service_without_the_capability_gives_no_browser_and_logs_why(caplog, monkeypatch):
    monkeypatch.setenv("DAIV_SANDBOX_BROWSER_ENABLED", "true")
    workspace = _browser_workspace(capability=False)

    with caplog.at_level(logging.ERROR, logger="daiv.sandbox"):
        await workspace.aresolve_browser(site_snapshot(sandbox_browser_enabled=True))

    assert workspace.browser is None
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == [NO_BROWSER_MESSAGE]


async def test_for_repo_submodule_adds_its_scoped_credential_before_its_publish():
    session = acquired_session(FakeSandboxClient.opened())
    session.aadd_repository = AsyncMock()
    session.refresh_credential = AsyncMock()
    workspace = SandboxWorkspace(session)
    handle = MagicMock(workspace_path="/workspace/repo/libs/lib")
    credential = object()
    handle.client.get_git_egress_credential.return_value = credential

    view = workspace.for_repo(handle)
    session.aadd_repository.assert_not_awaited()
    git = await view.authenticated_git()

    (repository, mint), _ = session.aadd_repository.await_args
    assert repository is handle.repository
    assert await mint() is credential
    handle.client.get_git_egress_credential.assert_called_once_with(handle.repository, scoped_only=True)
    session.refresh_credential.assert_not_awaited()
    assert git._runner == SandboxGitRunner(workspace.bash, repo_path="/workspace/repo/libs/lib")


async def test_plugins_wait_for_an_acquired_session():
    """A turn that skips the sandbox has no container to put them in."""
    workspace = SandboxWorkspace(SandboxSession(FakeSandboxClient.opened(), sandbox_spec()))
    plugin = RunPlugin("demo", "a" * 96, Manifest(name="demo"))

    await workspace.aplace_plugins([plugin])

    assert (workspace.plugins.placed, workspace.plugins.unplaced) == ((), ())
