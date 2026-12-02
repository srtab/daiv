import shlex
import subprocess  # noqa: S404
import traceback
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from git import GitCommandError, Repo

from automation.agent.workspace.git_runners import (
    GitResult,
    LocalGitRunner,
    SandboxGitProtocolError,
    SandboxGitRunner,
    _shell_quote,
)
from codebase.clients.base import GitAuthEnv
from core.sandbox.schemas import RunCommandResult, RunCommandsResponse
from tests.unit_tests.conftest import FakeSandboxClient, sandbox_backend_on, unacquired_backend


def _init_repo(tmp_path: Path) -> Repo:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    return Repo.init(repo_dir)


def _sandbox_runner(responses: dict[str, tuple[int, str]] | None = None) -> tuple[SandboxGitRunner, FakeSandboxClient]:
    client = FakeSandboxClient.opened(responses)
    return SandboxGitRunner(sandbox_backend_on(client, client.add_running_session("sid"))), client


def _replying(*results: RunCommandResult) -> MagicMock:
    client = MagicMock()
    client.run_commands = AsyncMock(return_value=RunCommandsResponse(results=list(results)))
    return client


def _capture_subprocess(monkeypatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs["env"]
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("automation.agent.workspace.git_runners.subprocess.run", fake_run)
    return captured


def test_shell_quote_passes_safe_args_through() -> None:
    assert _shell_quote("status") == "status"
    assert _shell_quote("--porcelain") == "--porcelain"
    assert _shell_quote("origin/main..HEAD") == "origin/main..HEAD"


@pytest.mark.parametrize(
    "arg",
    [
        "fix: thing",
        "don't",
        "line1\nline2",
        "$(id)",
        "`id`",
        "a;b",
        "a|b",
        "a&&b",
        "a*",
        'say "hi"',
        "back\\slash",
        "!bang",
        "#c",
        "",
    ],
)
def test_shell_quote_makes_a_shell_read_the_argument_verbatim(arg: str) -> None:
    assert shlex.split(_shell_quote(arg)) == [arg]


async def test_sandbox_runner_runs_git_in_the_workspace_repo() -> None:
    runner, client = _sandbox_runner({"status": (0, " M a.py\n")})

    result = await runner.run(("status", "--porcelain"))

    assert result == GitResult(exit_code=0, output=" M a.py\n")
    assert client.commands == ["git -C /workspace/repo status --porcelain"]


async def test_sandbox_runner_quotes_each_argument() -> None:
    runner, client = _sandbox_runner()

    await runner.run(("commit", "-m", "fix: don't break"))

    assert client.commands == ["git -C /workspace/repo commit -m 'fix: don'\\''t break'"]


async def test_sandbox_runner_reports_a_failure_without_raising() -> None:
    runner, _ = _sandbox_runner({"add -A": (1, "fatal: boom")})

    assert await runner.run(("add", "-A")) == GitResult(exit_code=1, output="fatal: boom")


async def test_sandbox_runner_batch_is_one_round_trip_that_runs_past_a_failure() -> None:
    """``diff --no-index`` exits 1 when it finds differences, so a batch must not stop there."""
    runner, client = _sandbox_runner({"diff --no-index": (1, "diff --git a/x b/x\n")})

    results = await runner.run_batch([("diff", "--no-index", "/dev/null", "x"), ("ls-files", "--others")])

    assert [r.exit_code for r in results] == [1, 0]
    assert len(client.calls_to("run_commands")) == 1


async def test_sandbox_runner_sequence_is_one_round_trip_that_stops_at_a_failure() -> None:
    runner, client = _sandbox_runner({"add -A": (1, "fatal: boom")})

    results = await runner.run_sequence([("add", "-A"), ("commit", "-m", "msg")])

    assert [r.exit_code for r in results] == [1]
    assert len(client.calls_to("run_commands")) == 1


async def test_sandbox_runner_sequence_raises_when_it_stops_without_a_failure() -> None:
    runner = SandboxGitRunner(
        sandbox_backend_on(_replying(RunCommandResult(command="git", exit_code=0, output="")), "sid")
    )

    with pytest.raises(SandboxGitProtocolError, match="1 results for git add, commit, run until one failed"):
        await runner.run_sequence([("add", "-A"), ("commit", "-m", "msg")])


async def test_local_runner_sequence_stops_at_the_first_failure(tmp_path: Path) -> None:
    runner = LocalGitRunner(_init_repo(tmp_path))

    results = await runner.run_sequence([("rev-parse", "--verify", "missing"), ("rev-parse", "--is-inside-work-tree")])

    assert len(results) == 1
    assert results[0].exit_code != 0


async def test_sandbox_runner_runs_git_in_its_repo_path() -> None:
    client = FakeSandboxClient.opened()
    runner = SandboxGitRunner(
        sandbox_backend_on(client, client.add_running_session("sid")), repo_path="/workspace/repos/g/mod"
    )

    await runner.run(("status",))

    assert client.commands == ["git -C /workspace/repos/g/mod status"]


async def test_sandbox_runner_raises_on_a_missing_result() -> None:
    runner = SandboxGitRunner(sandbox_backend_on(_replying(), "sid"))

    with pytest.raises(SandboxGitProtocolError, match="0 results for git status"):
        await runner.run(("status",))


async def test_sandbox_runner_lets_the_unbound_session_guard_propagate_unwrapped() -> None:
    runner = SandboxGitRunner(unacquired_backend())

    with pytest.raises(RuntimeError, match="not bound") as exc_info:
        await runner.run(("status",))

    assert type(exc_info.value) is RuntimeError


async def test_sandbox_runner_batch_raises_on_a_short_result_list() -> None:
    runner = SandboxGitRunner(
        sandbox_backend_on(_replying(RunCommandResult(command="git", exit_code=0, output="")), "sid")
    )

    with pytest.raises(SandboxGitProtocolError, match="1 results for 2 git commands"):
        await runner.run_batch([("status",), ("ls-files",)])


async def test_local_runner_batch_returns_results_in_input_order(tmp_path: Path) -> None:
    runner = LocalGitRunner(_init_repo(tmp_path))

    results = await runner.run_batch([("rev-parse", "--is-inside-work-tree"), ("rev-parse", "--verify", "missing")])

    assert results[0] == GitResult(exit_code=0, output="true\n")
    assert results[1].exit_code != 0


async def test_local_runner_folds_stderr_into_the_output(tmp_path: Path) -> None:
    result = await LocalGitRunner(_init_repo(tmp_path)).run(("rev-parse", "--verify", "missing"))

    assert result.exit_code != 0
    assert "fatal" in result.output


async def test_local_runner_reads_non_utf8_output_lossily(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    latin1_file = Path(repo.working_dir) / "latin1.txt"
    latin1_file.write_bytes(b"caf\xe9\n")

    result = await LocalGitRunner(repo).run(("diff", "--no-index", "/dev/null", str(latin1_file)))

    assert result.exit_code == 1
    assert "caf" in result.output


async def test_local_runner_spawn_failure_raises_without_the_credential_in_any_frame(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("automation.agent.workspace.git_runners.subprocess.run", MagicMock(side_effect=OSError("boom")))
    auth_env = GitAuthEnv.for_token("https://gitlab.com/group/repo.git", "sekret-token")
    secret = auth_env.header.get_secret_value()

    with pytest.raises(GitCommandError) as exc_info:
        await LocalGitRunner(_init_repo(tmp_path), auth_env=auth_env).run(("status",))

    assert exc_info.value.__context__ is None
    runner_frames = [
        frame
        for frame, _ in traceback.walk_tb(exc_info.value.__traceback__)
        if frame.f_globals["__name__"] == "automation.agent.workspace.git_runners"
    ]
    assert runner_frames
    assert all(secret not in repr(frame.f_locals) for frame in runner_frames)
    assert secret not in str(exc_info.value)


async def test_local_auth_env_reaches_git_but_never_persists_to_config(tmp_path: Path) -> None:
    """The credential reaches git through ``GIT_CONFIG_*`` env and is never written to ``.git/config``."""
    repo = _init_repo(tmp_path)
    auth_env = GitAuthEnv.for_token("https://gitlab.com/group/repo.git", "sekret-token")
    runner = LocalGitRunner(repo, auth_env=auth_env)

    result = await runner.run(("config", "--get", "http.https://gitlab.com/.extraheader"))
    assert "Authorization: Basic" in result.output

    config_on_disk = (Path(repo.working_dir) / ".git" / "config").read_text()
    assert "sekret-token" not in config_on_disk
    assert "extraheader" not in config_on_disk
    assert "GIT_CONFIG" not in config_on_disk


async def test_local_git_never_prompts_for_credentials(tmp_path: Path, monkeypatch) -> None:
    """Prompting stays disabled alongside a credential, so a rejected one fails fast as an auth error."""
    repo = _init_repo(tmp_path)
    captured = _capture_subprocess(monkeypatch)

    auth_env = GitAuthEnv.for_token("https://gitlab.com/group/repo.git", "tok")
    await LocalGitRunner(repo, auth_env=auth_env).run(("status",))
    assert "Authorization: Basic" in captured["env"]["GIT_CONFIG_VALUE_0"]
    assert captured["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert captured["env"]["GIT_ASKPASS"] == ""


async def test_local_git_env_keeps_only_what_git_needs(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    worker_env = {
        "PATH": "/usr/bin",
        "HOME": "/home/daiv",
        "https_proxy": "http://proxy:3128",
        "DAIV_ENCRYPTION_KEY": "k",
    }
    monkeypatch.setattr("automation.agent.workspace.git_runners.os.environ", worker_env)
    captured = _capture_subprocess(monkeypatch)

    await LocalGitRunner(repo).run(("status",))

    assert captured["env"] == {
        "PATH": "/usr/bin",
        "HOME": "/home/daiv",
        "https_proxy": "http://proxy:3128",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
    }


async def test_local_git_disables_command_hooks(tmp_path: Path, monkeypatch) -> None:
    captured = _capture_subprocess(monkeypatch)
    repo = _init_repo(tmp_path)

    await LocalGitRunner(repo).run(("status", "--porcelain"))
    assert captured["cmd"] == [
        "git",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-C",
        repo.working_dir,
        "status",
        "--porcelain",
    ]

    await LocalGitRunner(repo).run(("diff", "HEAD"))
    assert captured["cmd"][-4:] == ["diff", "--no-ext-diff", "--no-textconv", "HEAD"]


async def test_local_git_never_runs_a_planted_command(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    work = Path(repo.working_dir)
    marker = tmp_path / "ran"
    planted = f"touch {marker}"
    with repo.config_writer() as config:
        config.set_value("core", "fsmonitor", planted)
        config.set_value("diff", "external", planted)
        config.set_value('diff "planted"', "textconv", planted)
        config.set_value("user", "name", "DAIV")
        config.set_value("user", "email", "daiv@example.com")
    hook = work / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\n{planted}\n")
    hook.chmod(0o755)
    (work / ".gitattributes").write_text("*.txt diff=planted\n")
    (work / "a.txt").write_text("one\n")
    runner = LocalGitRunner(repo)
    for args in (("add", "-A"), ("commit", "-m", "init")):
        assert (await runner.run(args)).exit_code == 0
    (work / "a.txt").write_text("two\n")

    for args in (("status", "--porcelain"), ("diff", "HEAD"), ("commit", "-am", "two")):
        assert (await runner.run(args)).exit_code == 0, args

    assert not marker.exists()
