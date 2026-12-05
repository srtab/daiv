from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest

from automation.agent.middlewares.git_platform.cli import CliInvocation, check_subcommand, run_cli
from automation.agent.middlewares.git_platform.github import GITHUB_CLI
from automation.agent.middlewares.git_platform.gitlab import GITLAB_CLI
from tests.unit_tests.automation.agent.middlewares.git_platform.conftest import cli_process, gitlab_runtime
from tests.unit_tests.conftest import recording_backend

PLATFORMS = [pytest.param(GITLAB_CLI, "project-issue", id="gitlab"), pytest.param(GITHUB_CLI, "issue", id="github")]


async def _run(cli, invocation, *, to_file=False):
    return await run_cli(cli, invocation, gitlab_runtime(), to_file=to_file, backend=recording_backend())


@pytest.mark.parametrize(("cli", "resource"), PLATFORMS)
def test_an_empty_action_is_an_incomplete_subcommand(cli, resource):
    result = check_subcommand(cli, f'{resource} ""')

    assert result == f"error: Incomplete subcommand. Expected format: '{cli.usage}'. Got: '{resource} \"\"'"


@pytest.mark.parametrize(("cli", "resource"), PLATFORMS)
async def test_a_timeout_kills_the_process_and_names_the_limit(cli, resource):
    proc = Mock(kill=Mock(), wait=AsyncMock(), communicate=AsyncMock(side_effect=TimeoutError()))

    with (
        patch("automation.agent.middlewares.git_platform.cli.DEFAULT_CLI_TIMEOUT", 7),
        patch("automation.agent.middlewares.git_platform.cli.asyncio.create_subprocess_exec", return_value=proc),
    ):
        result = await _run(cli, CliInvocation(args=[resource, "list"], env={}))

    assert result.startswith(f"error: {cli.display_name} command timed out after 7 seconds.")
    proc.kill.assert_called_once()


async def test_postprocess_shapes_the_output_before_it_is_written():
    backend = recording_backend()
    invocation = CliInvocation(args=["project-job", "trace"], env={}, postprocess=str.upper)

    with cli_process(stdout=b"raw log\n"):
        await run_cli(GITLAB_CLI, invocation, gitlab_runtime(), to_file=True, backend=backend)

    assert backend.awrite.call_args.args[1] == "RAW LOG"


class TestPublishedTextIsRepoRelative:
    def test_text_flag_values_are_rewritten_in_every_form(self):
        command = check_subcommand(
            GITHUB_CLI,
            'pr create --title "Fix /workspace/repo/a.py" --body="See /workspace/repo/b.py" '
            "-db/workspace/repo/c.py --head /workspace/repo/d",
        )

        assert not isinstance(command, str)
        assert command.args.argv() == [
            "--title=Fix a.py",
            "--body=See b.py",
            "--draft",
            "--body=c.py",
            "--head=/workspace/repo/d",
        ]

    def test_a_short_flag_is_rewritten_only_where_it_carries_text(self):
        command = check_subcommand(GITHUB_CLI, "issue develop 1 -b /workspace/repo/base")

        assert not isinstance(command, str)
        assert command.args.value("--base") == "/workspace/repo/base"

    @pytest.mark.parametrize(
        "subcommand",
        [
            'project-issue update --iid 1 --description "See /workspace/repo/a.py"',
            'project-merge-request-draft-note create --mr-iid 1 --note "See /workspace/repo/a.py"',
        ],
    )
    def test_gitlab_text_flags_are_rewritten(self, subcommand):
        command = check_subcommand(GITLAB_CLI, subcommand)

        assert not isinstance(command, str)
        assert command.args.argv()[-1].endswith("=See a.py")

    def test_a_position_keeps_its_paths(self):
        position = '{"new_path": "/workspace/repo/d.py"}'
        command = check_subcommand(
            GITLAB_CLI, f"project-merge-request-discussion create --mr-iid 1 --body x --position '{position}'"
        )

        assert not isinstance(command, str)
        assert command.args.value("--position") == position
