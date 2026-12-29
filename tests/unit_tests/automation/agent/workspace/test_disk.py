import threading
from unittest.mock import MagicMock

import pytest
from skills.catalog import SkillCatalog

from automation.agent.workspace.backends import WORKSPACE_FENCE_PERMISSIONS
from automation.agent.workspace.disk import DiskWorkspace
from automation.agent.workspace.git_runners import LocalGitRunner
from codebase.clients.base import GitAuthEnv
from tests.unit_tests.conftest import disabled_catalog, folder_catalog, write_skill


def _ctx(clone, skills=None) -> MagicMock:
    ctx = MagicMock()
    ctx.gitrepo.working_dir = str(clone)
    ctx.extra_repos = ()
    ctx.skills = SkillCatalog() if skills is None else skills
    return ctx


def test_a_disk_workspace_is_fenced_has_no_shell_and_is_always_ready(tmp_path):
    workspace = DiskWorkspace(_ctx(tmp_path))

    assert (workspace.bash, workspace.session, workspace.is_ready) == (None, None, True)
    assert workspace.fs_permissions is WORKSPACE_FENCE_PERMISSIONS


async def test_its_files_are_the_clone_under_workspace_repo(tmp_path):
    clone = tmp_path / "repo"
    clone.mkdir()
    (clone / "README.md").write_text("hello\n")

    [response] = await DiskWorkspace(_ctx(clone)).backend.adownload_files(["/workspace/repo/README.md"])

    assert response.content == b"hello\n"


async def test_it_holds_the_skills_of_its_own_run_whatever_another_run_beside_it_has(tmp_path):
    workspaces = []
    for run in ("before", "after"):
        clone = tmp_path / run / "repo"
        clone.mkdir(parents=True)
        write_skill(tmp_path / f"skills-{run}", "deploy", run)
        (tmp_path / f"skills-{run}" / "broken").mkdir()
        workspace = DiskWorkspace(_ctx(clone, folder_catalog(tmp_path / f"skills-{run}")))
        await workspace.aplace_skills()
        workspaces.append(workspace)

    for run, workspace in zip(("before", "after"), workspaces, strict=True):
        [response] = await workspace.backend.adownload_files(["/workspace/skills/deploy/SKILL.md"])

        assert f"description: {run}".encode() in response.content
        assert workspace.skills_provisioning_errors == ["Cannot load skill 'broken': no readable SKILL.md"]


async def test_it_holds_no_file_of_a_disabled_skill(tmp_path):
    write_skill(tmp_path / "skills", "deploy", "x")
    workspace = DiskWorkspace(_ctx(tmp_path, disabled_catalog(folder_catalog(tmp_path / "skills"))))

    await workspace.aplace_skills()

    [response] = await workspace.backend.adownload_files(["/workspace/skills/deploy/SKILL.md"])
    assert response.content is None


def test_its_git_runs_over_the_clone_without_a_credential(tmp_path):
    ctx = _ctx(tmp_path)

    assert DiskWorkspace(ctx).git._runner == LocalGitRunner(ctx.gitrepo)


async def test_authenticated_git_mints_a_credential_each_time_it_is_asked(tmp_path):
    """A publish can come long after the executor built the workspace at turn start, so the credential is minted when
    the publish asks for it, and never before."""
    ctx = _ctx(tmp_path)
    auth_env = GitAuthEnv.for_token("https://gitlab.com/owner/repo.git", "tok")
    mint = ctx.repo.client.get_git_auth_env
    mint.return_value = auth_env

    workspace = DiskWorkspace(ctx)
    mint.assert_not_called()
    first = await workspace.authenticated_git()
    await workspace.authenticated_git()

    assert first._runner == LocalGitRunner(ctx.gitrepo, auth_env=auth_env)
    assert mint.call_count == 2
    mint.assert_called_with(ctx.repository)


async def test_a_disk_read_returns_the_file_whole_whatever_the_cap(tmp_path):
    """The cap bounds a transfer over the wire; a local read has none, so the artifact store enforces the limit."""
    clone = tmp_path / "repo"
    clone.mkdir()
    (clone / "report.md").write_bytes(b"x" * 10)

    response = await DiskWorkspace(_ctx(clone)).download_file("/workspace/repo/report.md", max_bytes=1)

    assert (response.content, response.error) == (b"x" * 10, None)


async def test_authenticated_git_mints_off_the_event_loop(tmp_path):
    """The mint is a blocking platform call, so it must not run on the loop the agent shares."""
    mint_threads = []

    def _mint(_repository):
        mint_threads.append(threading.get_ident())
        return GitAuthEnv.for_token("https://gitlab.com/owner/repo.git", "tok")

    ctx = _ctx(tmp_path)
    ctx.repo.client.get_git_auth_env.side_effect = _mint
    await DiskWorkspace(ctx).authenticated_git()

    assert mint_threads
    assert threading.get_ident() not in mint_threads


async def test_authenticated_git_leaves_the_credential_off_the_workspaces_own_git(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.repo.client.get_git_auth_env.return_value = GitAuthEnv.for_token("https://gitlab.com/owner/repo.git", "tok")

    workspace = DiskWorkspace(ctx)
    await workspace.authenticated_git()

    assert workspace.git._runner == LocalGitRunner(ctx.gitrepo)


async def test_a_failed_mint_is_raised(tmp_path):
    """No clone-side credential exists to fall back on, unlike a sandbox's turn-start token."""
    ctx = _ctx(tmp_path)
    ctx.repo.client.get_git_auth_env.side_effect = RuntimeError("mint failed")

    with pytest.raises(RuntimeError, match="mint failed"):
        await DiskWorkspace(ctx).authenticated_git()


async def test_a_file_in_the_scratch_dir_is_downloaded_through_the_backend(tmp_path):
    workspace = DiskWorkspace(_ctx(tmp_path))
    await workspace.backend.awrite("/workspace/tmp/report.md", "findings\n")

    response = await workspace.download_file("/workspace/tmp/report.md", max_bytes=1)

    assert (response.content, response.error) == (b"findings\n", None)


async def test_a_missing_file_downloads_as_an_error(tmp_path):
    response = await DiskWorkspace(_ctx(tmp_path)).download_file("/workspace/tmp/nope.md", max_bytes=1)

    assert response.content is None
    assert response.error is not None


async def test_a_directory_downloads_as_an_error(tmp_path):
    clone = tmp_path / "repo"
    (clone / "pkg").mkdir(parents=True)

    response = await DiskWorkspace(_ctx(clone)).download_file("/workspace/repo/pkg", max_bytes=1)

    assert response.content is None
    assert response.error is not None


def test_a_disk_workspace_sits_at_the_main_repo_path(tmp_path):
    assert DiskWorkspace(_ctx(tmp_path)).repo_path == "/workspace/repo"


async def test_extra_repos_are_routed_at_their_workspace_paths(tmp_path):
    mod = MagicMock(workspace_path="/workspace/repos/g/mod")
    mod.repository.slug = "g/mod"
    mod.gitrepo.working_dir = str(tmp_path / "mod")
    (tmp_path / "mod").mkdir()
    (tmp_path / "mod" / "README.md").write_text("mod\n")
    ctx = _ctx(tmp_path)
    ctx.extra_repos = (mod,)

    [response] = await DiskWorkspace(ctx).backend.adownload_files(["/workspace/repos/g/mod/README.md"])

    assert response.content == b"mod\n"


async def test_for_repo_sibling_runs_git_in_its_clone_and_mints_its_auth(tmp_path):
    ctx = _ctx(tmp_path)
    sibling = MagicMock(submodule=None, workspace_path="/workspace/repos/g/mod")
    sibling.repository.slug = "g/mod"
    auth_env = GitAuthEnv.for_token("https://gitlab.com/g/mod.git", "tok")
    sibling.client.get_git_auth_env.return_value = auth_env
    workspace = DiskWorkspace(ctx)

    view = workspace.for_repo(sibling)

    assert view.repo_path == "/workspace/repos/g/mod"
    assert view.backend is workspace.backend
    assert (await view.authenticated_git())._runner == LocalGitRunner(sibling.gitrepo, auth_env=auth_env)
    sibling.client.get_git_auth_env.assert_called_once_with(sibling.repository)
    ctx.repo.client.get_git_auth_env.assert_not_called()


async def test_a_disk_workspace_never_has_a_browser(tmp_path):
    from tests.unit_tests.conftest import site_snapshot

    workspace = DiskWorkspace(_ctx(tmp_path))
    await workspace.aresolve_browser(site_snapshot(sandbox_browser_enabled=True))

    assert workspace.browser is None


async def test_for_repo_submodule_runs_git_in_its_checkout_with_its_scoped_auth(tmp_path):
    ctx = _ctx(tmp_path)
    sub = MagicMock(workspace_path="/workspace/repo/libs/lib")
    auth_env = GitAuthEnv.for_token("https://gitlab.com/g/lib.git", "tok")
    sub.client.get_git_auth_env.return_value = auth_env

    view = DiskWorkspace(ctx).for_repo(sub)

    assert view.repo_path == "/workspace/repo/libs/lib"
    assert (await view.authenticated_git())._runner == LocalGitRunner(sub.gitrepo, auth_env=auth_env)
    sub.client.get_git_auth_env.assert_called_once_with(sub.repository, scoped_only=True)
