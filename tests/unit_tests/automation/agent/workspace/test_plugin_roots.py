"""The sandbox tests run the real shell commands, with ``/workspace`` moved to a folder of the test's own."""

from __future__ import annotations

import dataclasses
import gzip
import logging
import shutil
import subprocess  # noqa: S404
from types import SimpleNamespace
from unittest.mock import AsyncMock

from django.core.files.storage import InMemoryStorage

import httpx
import pytest
from deepagents.backends.protocol import FileUploadResponse

from automation.agent.workspace.backends import build_disk_workspace_backend
from automation.agent.workspace.plugin_roots import DiskPluginRoots, SandboxPluginRoots
from automation.agent.workspace.session import SandboxAcquisition
from core.sandbox.schemas import RunCommandResult, RunCommandsResponse
from tests.unit_tests.plugins.helpers import plugin_json, run_plugin, skill


@pytest.fixture(autouse=True)
def storage(monkeypatch):
    store = InMemoryStorage()
    monkeypatch.setattr("core.archives.default_storage", store)
    return store


def _plugin(name: str = "demo", **files: str):
    contents = plugin_json(name=name) | {"skills/hello/SKILL.md": skill("Says hello"), "run.sh": "echo hi"} | files
    return run_plugin(contents, executable=("run.sh",))


def _tree(root) -> set[str]:
    return {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()}


DEMO_FILES = {".claude-plugin/plugin.json", "skills/hello/SKILL.md", "run.sh"}


class Container:
    """A container's files and shell, for the backend of the runs that reuse it."""

    def __init__(self, tmp_path) -> None:
        self.workspace = tmp_path / "workspace"
        self.workspace.mkdir()
        self.uploads: list[str] = []
        self.calls: list[tuple[int, int | None]] = []

    @property
    def plugins(self):
        return self.workspace / "plugins"

    async def aupload_files(self, files):
        responses = []
        for path, content in files:
            target = self.workspace / path.removeprefix("/workspace/")
            if target.exists():
                responses.append(FileUploadResponse(path=path, error="already exists"))
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            self.uploads.append(path)
            responses.append(FileUploadResponse(path=path))
        return responses

    async def run_commands(self, commands, *, fail_fast, timeout=None):
        self.calls.append((len(commands), timeout))
        results = []
        for command in commands:
            done = subprocess.run(  # noqa: ASYNC221, S603
                ["/bin/bash", "-o", "pipefail", "-c", command.replace("/workspace", str(self.workspace))],
                capture_output=True,
                text=True,
                check=False,
            )
            results.append(
                RunCommandResult(command=command, output=done.stdout + done.stderr, exit_code=done.returncode)
            )
            if fail_fast and done.returncode != 0:
                break
        return RunCommandsResponse(results=results)

    async def start_run(self, *plugins, acquisition=SandboxAcquisition.WARM) -> SandboxPluginRoots:
        self.uploads.clear()
        self.calls.clear()
        roots = SandboxPluginRoots(SimpleNamespace(acquisition=acquisition), self)
        await roots.aplace(plugins)
        return roots


@pytest.fixture
def container(tmp_path):
    return Container(tmp_path)


class TestDisk:
    async def test_unpacks_each_plugin_as_installed(self, tmp_path):
        roots = DiskPluginRoots(tmp_path / "plugins")

        await roots.aplace([_plugin(), _plugin("other")])

        assert [plugin.name for plugin in roots.placed] == ["demo", "other"]
        assert _tree(tmp_path / "plugins" / "demo") == DEMO_FILES
        assert (tmp_path / "plugins" / "demo" / "run.sh").stat().st_mode & 0o111

    async def test_a_plugin_whose_archive_is_gone_is_left_out(self, tmp_path, storage, caplog):
        demo, other = _plugin(), _plugin("other")
        storage.delete(f"plugins/{demo.archive_digest}")
        roots = DiskPluginRoots(tmp_path / "plugins")

        with caplog.at_level(logging.ERROR, logger="daiv.tools"):
            await roots.aplace([demo, other])

        assert ([p.name for p in roots.placed], [p.name for p in roots.unplaced]) == (["other"], ["demo"])
        assert not (tmp_path / "plugins" / "demo").exists()
        assert "Could not place the plugin 'demo'" in caplog.text

    async def test_the_file_tools_read_a_root_and_change_nothing_in_it(self, tmp_path):
        clone, plugins = tmp_path / "repo", tmp_path / "plugins"
        clone.mkdir()
        await DiskPluginRoots(plugins).aplace([_plugin()])
        backend = build_disk_workspace_backend(clone, plugins_dir=plugins)
        path = "/workspace/plugins/demo/run.sh"

        [read] = await backend.adownload_files([path])
        results = [
            await backend.awrite("/workspace/plugins/demo/new.md", "x"),
            await backend.aedit(path, "echo hi", "echo bye"),
            await backend.adelete(path),
        ]

        assert read.content == b"echo hi"
        assert all("plugins directory is read-only" in result.error for result in results)
        assert _tree(plugins / "demo") == DEMO_FILES
        assert (plugins / "demo" / "run.sh").read_text() == "echo hi"


class TestSandbox:
    async def test_a_new_container_gets_each_plugin_as_installed(self, container):
        roots = await container.start_run(_plugin(), _plugin("other"), acquisition=SandboxAcquisition.NEW)

        assert [plugin.name for plugin in roots.placed] == ["demo", "other"]
        assert _tree(container.plugins / "demo") == DEMO_FILES
        assert (container.plugins / "demo" / "run.sh").stat().st_mode & 0o111
        assert not (container.plugins / "demo" / "skills/hello/SKILL.md").stat().st_mode & 0o111
        assert (len(container.uploads), container.calls) == (2, [(2, 0)])

    async def test_a_warm_container_unpacks_every_missing_plugin_in_one_call(self, container):
        """With no per-command limit, since the sandbox skips every command after one that hits it."""
        demo, other, third = (_plugin(name) for name in ("demo", "other", "third"))
        await container.start_run(demo, acquisition=SandboxAcquisition.NEW)

        roots = await container.start_run(demo, other, third)

        assert roots.placed == (demo, other, third)
        assert container.calls == [(4, 0), (2, 0)]

    async def test_two_plugins_of_the_same_files_are_both_placed(self, container):
        """Without a ``plugin.json`` a plugin is named after its folder, so two can share one archive."""
        demo = _plugin()
        fork = dataclasses.replace(demo, name="fork")

        roots = await container.start_run(demo, fork, acquisition=SandboxAcquisition.NEW)

        assert roots.placed == (demo, fork)
        assert len(container.uploads) == 1
        assert _tree(container.plugins / "fork") == DEMO_FILES

    async def test_a_new_container_is_left_alone_without_plugins(self):
        backend = AsyncMock()

        await SandboxPluginRoots(SimpleNamespace(acquisition=SandboxAcquisition.NEW), backend).aplace([])

        backend.run_commands.assert_not_awaited()

    async def test_a_matching_warm_container_uploads_nothing(self, container):
        demo = _plugin()
        await container.start_run(demo, acquisition=SandboxAcquisition.NEW)

        roots = await container.start_run(demo)

        assert (roots.placed, container.uploads) == ((demo,), [])
        assert _tree(container.plugins / "demo") == DEMO_FILES

    async def test_a_warm_container_loses_the_roots_outside_the_set(self, container):
        await container.start_run(_plugin(), acquisition=SandboxAcquisition.NEW)

        await container.start_run(_plugin("other"))
        assert [path.name for path in container.plugins.iterdir()] == ["other"]

        await container.start_run()
        assert not container.plugins.exists()
        assert _tree(container.workspace) == set()

    async def test_a_warm_container_gets_the_other_plugin_of_the_same_name(self, container):
        """As when an admin installs a plugin that hides the person's own."""
        personal, shared = _plugin(**{"mine.md": "x"}), _plugin(**{"shared.md": "x"})
        await container.start_run(personal, acquisition=SandboxAcquisition.NEW)

        await container.start_run(shared)
        assert _tree(container.plugins / "demo") == DEMO_FILES | {"shared.md"}

        await container.start_run(personal)
        assert _tree(container.plugins / "demo") == DEMO_FILES | {"mine.md"}

    async def test_a_warm_container_gets_the_new_version_of_a_plugin(self, container):
        await container.start_run(_plugin(**{"old.md": "old"}), acquisition=SandboxAcquisition.NEW)

        await container.start_run(_plugin(**{"new.md": "new"}))

        assert _tree(container.plugins / "demo") == DEMO_FILES | {"new.md"}

    @pytest.mark.parametrize(
        "command",
        [
            "echo changed > plugins/demo/run.sh",
            "chmod 644 plugins/demo/run.sh",
            "rm -rf plugins/demo/skills",
            "echo x > plugins/demo/extra.md",
            "chmod -R a-w plugins/demo",
            "mkdir plugins/smuggled && echo x > plugins/smuggled/SKILL.md",
            "echo changed > plugins/demo/run.sh; for f in .plugins/*; do echo x > $f; done",
            "rm -rf .plugins && ln -s plugins .plugins",
        ],
    )
    async def test_a_warm_container_gets_back_what_a_command_changed(self, container, command):
        demo = _plugin()
        await container.start_run(demo, acquisition=SandboxAcquisition.NEW)
        subprocess.run(["/bin/bash", "-c", command], cwd=container.workspace, check=True)  # noqa: ASYNC221, S603

        roots = await container.start_run(demo)

        assert roots.placed == (demo,)
        assert [path.name for path in container.plugins.iterdir()] == ["demo"]
        assert _tree(container.plugins / "demo") == DEMO_FILES
        assert (container.plugins / "demo" / "run.sh").read_text() == "echo hi"
        assert (container.plugins / "demo" / "run.sh").stat().st_mode & 0o777 == 0o755

    @pytest.mark.parametrize(
        ("altered", "hashed"),
        [(gzip.compress(bytes(200_000)), 50_000), (gzip.compress(b"") * 5000, None)],
        ids=["large when unpacked", "large itself"],
    )
    async def test_a_kept_archive_is_read_only_so_far(self, container, tmp_path, monkeypatch, altered, hashed):
        """What a command left there could take longer to unpack than the whole call may last."""
        monkeypatch.setattr(SandboxPluginRoots, "MAX_KEPT_BYTES", 50_000)
        demo = _plugin()
        await container.start_run(demo, acquisition=SandboxAcquisition.NEW)
        (container.workspace / ".plugins" / f"{demo.archive_digest}.tar.gz").write_bytes(altered)
        read, tools = tmp_path / "read", tmp_path / "tools"
        tools.mkdir()
        (tools / "sha384sum").write_text(f'#!/bin/sh\ntee "{read}" | {shutil.which("sha384sum")}\n')
        (tools / "sha384sum").chmod(0o755)
        monkeypatch.setenv("PATH", str(tools), prepend=":")

        roots = await container.start_run(demo)

        assert (roots.placed, len(container.uploads)) == ((demo,), 1)
        assert (read.stat().st_size if read.exists() else None) == hashed

    async def test_a_link_in_place_of_the_roots_is_not_followed(self, container):
        repo = container.workspace / "repo"
        repo.mkdir()
        (repo / "main.py").write_text("code")
        container.plugins.symlink_to(repo)

        await container.start_run(_plugin())

        assert (repo / "main.py").read_text() == "code"
        assert _tree(repo) == {"main.py"}
        assert not container.plugins.is_symlink()

    async def test_a_plugin_keeps_its_hooks_data_while_every_run_has_it(self, container):
        kept, gone = (dataclasses.replace(_plugin(name), plugin_id=number) for name, number in (("a", 1), ("b", 2)))
        await container.start_run(kept, gone, acquisition=SandboxAcquisition.NEW)
        hooks = container.workspace / ".plugins"
        for path in ("data/1/count", "data/2/count", "event-ab/event.json"):
            (hooks / path).parent.mkdir(parents=True)
            (hooks / path).write_text("1")

        await container.start_run(kept)

        assert _tree(hooks) == {f"{kept.archive_digest}.tar.gz", "data/1/count"}

    @pytest.mark.parametrize("linked", ["data", "data/1"])
    async def test_a_link_in_place_of_a_hooks_data_is_not_followed(self, container, linked):
        plugin = dataclasses.replace(_plugin(), plugin_id=1)
        await container.start_run(plugin, acquisition=SandboxAcquisition.NEW)
        repo = container.workspace / "repo"
        (repo / "1").mkdir(parents=True)
        (repo / "2").mkdir()
        (container.workspace / ".plugins" / linked).parent.mkdir(exist_ok=True)
        (container.workspace / ".plugins" / linked).symlink_to(repo)

        roots = await container.start_run(plugin)

        assert roots.placed == (plugin,)
        assert not (container.workspace / ".plugins" / linked).exists()
        assert {path.name for path in repo.iterdir()} == {"1", "2"}

    async def test_a_plugin_that_does_not_upload_is_left_out(self, container, caplog):
        upload = container.aupload_files

        async def refuse_demo(files):
            if demo.archive_digest in files[0][0]:
                raise httpx.ConnectError("down")
            return await upload(files)

        demo, other = _plugin(), _plugin("other")
        container.aupload_files = refuse_demo

        with caplog.at_level(logging.ERROR, logger="daiv.tools"):
            roots = await container.start_run(demo, other, acquisition=SandboxAcquisition.NEW)

        assert (roots.placed, roots.unplaced) == ((other,), (demo,))
        assert "Could not place the plugin 'demo'" in caplog.text

    async def test_a_plugin_that_does_not_unpack_is_left_out_with_no_partial_root(self, container, caplog):
        name = "n" * 300
        demo, other = _plugin(**{f"{name}.md": "x"}), _plugin("other")

        with caplog.at_level(logging.ERROR, logger="daiv.tools"):
            roots = await container.start_run(demo, other, acquisition=SandboxAcquisition.NEW)

        assert (roots.placed, roots.unplaced) == ((other,), (demo,))
        assert [path.name for path in container.plugins.iterdir()] == ["other"]
        assert "Could not place the plugin 'demo'" in caplog.text
        assert "File name too long" in caplog.text

    async def test_a_lost_unpack_call_leaves_the_run_without_the_new_plugins(self, container, caplog):
        demo, other = _plugin(), _plugin("other")
        container.run_commands = AsyncMock(side_effect=httpx.ReadTimeout("slow"))

        with caplog.at_level(logging.ERROR, logger="daiv.tools"):
            roots = await container.start_run(demo, other, acquisition=SandboxAcquisition.NEW)

        assert (roots.placed, roots.unplaced) == ((), (demo, other))
        assert [record.getMessage() for record in caplog.records] == ["Could not unpack the plugins 'demo', 'other'"]

    async def test_roots_that_can_not_be_cleared_leave_the_run_without_plugins(self, container, caplog):
        demo = _plugin()
        container.run_commands = AsyncMock(
            return_value=RunCommandsResponse(results=[RunCommandResult(command="", output="denied", exit_code=1)] * 2)
        )

        with caplog.at_level(logging.ERROR, logger="daiv.tools"):
            roots = await container.start_run(demo)

        assert (roots.placed, roots.unplaced) == ((), (demo,))
        assert "denied" in caplog.text
