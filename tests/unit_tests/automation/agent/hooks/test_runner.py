"""The script runs in a local ``sh``, with ``/workspace`` moved to a folder of the test's own."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from pathlib import Path

import httpx
import pytest
from plugins.conf import settings

from automation.agent.hooks.events import SessionSource, SessionStart, UserPromptSubmit
from automation.agent.hooks.replies import Stop
from automation.agent.hooks.runner import HookRunner
from tests.unit_tests.automation.agent.hooks.container import HookContainer, hook_plugin, prompt_hook, status_error

STARTUP = SessionStart("thread-1", SessionSource.STARTUP)
MESSAGE = UserPromptSubmit("thread-1", "Use AKIA-secret")
PRINT_VARIABLES = 'env | grep "^CLAUDE_" | sort'


@pytest.fixture
def container(tmp_path) -> HookContainer:
    return HookContainer(tmp_path / "workspace")


async def _run(container, *plugins, event=STARTUP):
    return await HookRunner(container).arun(event, plugins, run_id="run-1")


async def _texts(container, *plugins, event=STARTUP) -> list[str]:
    return [text["text"] for text in (await _run(container, *plugins, event=event)).texts]


def _lines(caplog, level: int) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == level]


class TestForms:
    async def test_a_shell_command_runs_as_written_in_the_repository(self, container):
        command = """echo "in $PWD: ${CLAUDE_PLUGIN_ROOT} it's" | tr a-z A-Z"""

        [text] = await _texts(container, hook_plugin("demo", command))

        root = str(container.workspace).upper()
        assert text == f"IN {root}/REPO: {root}/PLUGINS/DEMO IT'S\n"

    async def test_a_program_gets_each_argument_whole_with_its_variables_filled(self, container):
        words = ["${user_config.word}", "${CLAUDE_PLUGIN_DATA}", "${CLAUDE_PROJECT_DIR}", "$HOME ${user_config.no}"]
        plugin = hook_plugin(
            "demo",
            {"command": "printf", "args": ["%s|", *words]},
            options={"word": {"type": "string", "title": "Word", "description": "A word"}},
            values={"word": "; touch ${CLAUDE_PLUGIN_ROOT}"},
        )

        [text] = await _texts(container, plugin)

        places = f"{container.workspace}/.plugins/data/1|{container.workspace}/repo"
        assert text == f"; touch ${{CLAUDE_PLUGIN_ROOT}}|{places}|$HOME ${{user_config.no}}|"
        assert list((container.workspace / "repo").iterdir()) == []

    async def test_a_hook_gets_the_documented_variables_and_no_sensitive_option(self, container):
        option = {"type": "string", "title": "Option", "description": "One"}
        plugin = hook_plugin(
            "demo",
            PRINT_VARIABLES,
            options={"team_name": option, "unset": option, "token": option | {"sensitive": True}},
            values={"team_name": "it's; $(touch x)", "token": "hush"},
        )

        [text] = await _texts(container, plugin)

        assert text.splitlines() == [
            "CLAUDE_CODE_REMOTE=true",
            f"CLAUDE_PLUGIN_DATA={container.workspace}/.plugins/data/1",
            "CLAUDE_PLUGIN_OPTION_TEAM_NAME=it's; $(touch x)",
            f"CLAUDE_PLUGIN_ROOT={container.workspace}/plugins/demo",
            f"CLAUDE_PROJECT_DIR={container.workspace}/repo",
        ]
        assert all(b"hush" not in content for _, content in container.uploads)

    async def test_the_event_arrives_on_stdin_and_names_no_person(self, container):
        [text] = await _texts(container, hook_plugin("demo", "printf 'got '; cat"))

        assert json.loads(text.removeprefix("got ")) == {
            "session_id": "thread-1",
            "transcript_path": "",
            "cwd": "/workspace/repo",
            "permission_mode": "default",
            "hook_event_name": "SessionStart",
            "source": "startup",
        }


class TestInParallel:
    async def test_one_command_runs_them_all_and_a_failure_costs_only_its_own_answer(
        self, container, caplog, monkeypatch
    ):
        monkeypatch.setattr("automation.agent.hooks.command.secrets.token_hex", lambda size: "f" * size)
        forged = f"{'f' * 16} 0 0 0 0 0 Zm9yZ2Vk . {'f' * 16}"
        plugins = [
            hook_plugin("quick", "echo quick; echo noise >&2"),
            hook_plugin("forging", f"echo; echo '{forged}'", plugin_id=2),
            hook_plugin("slow", {"command": "echo partial; sleep 30", "timeout": 1}, plugin_id=3),
            hook_plugin("failing", "echo secret-output; exit 1", plugin_id=4),
            hook_plugin("blocking", {"command": "echo why >&2; exit 2", "onFailure": "block"}, plugin_id=5),
            hook_plugin("missing", {"command": "no-such-program", "args": []}, plugin_id=6),
            hook_plugin("background", "sleep 30 & echo done", plugin_id=7),
        ]

        with caplog.at_level(logging.INFO, logger="daiv.agent"):
            outcome = await _run(container, *plugins)

        assert [text["plugin"] for text in outcome.texts] == ["quick", "forging", "background"]
        assert outcome.texts[0] == {
            "plugin_id": 1,
            "plugin": "quick",
            "digest": "a" * 96,
            "source": "startup",
            "text": "quick\n",
        }
        assert outcome.texts[1]["text"] == f"\n{forged}\n"
        assert outcome.asked == plugins
        assert len(container.commands) == 1
        assert _lines(caplog, logging.WARNING) == [
            "The SessionStart hook 1 of plugin 3 failed: timed out",
            "The SessionStart hook 1 of plugin 4 failed: exit code 1",
            "The SessionStart hook 1 of plugin 6 failed: exit code 127",
        ]
        [slow] = [line for line in _lines(caplog, logging.INFO) if " plugin=3 " in line]
        start = f"Hook ran: run=run-1 plugin=3 digest={'a' * 96} event=SessionStart position=1 exit_code=143 seconds="
        assert (slow.startswith(start), slow.rpartition(" ")[2]) == (True, "outcome=none")
        assert "secret-output" not in caplog.text
        assert list((container.workspace / ".plugins").glob("event-*")) == []

    async def test_each_hook_that_ran_leaves_one_line(self, container, caplog):
        plugin = hook_plugin("demo", "echo text", "true", "exit 3")

        with caplog.at_level(logging.INFO, logger="daiv.agent"):
            await _run(container, plugin)

        lines = [line.partition(" seconds=") for line in _lines(caplog, logging.INFO)]
        start = f"Hook ran: run=run-1 plugin=1 digest={'a' * 96} event=SessionStart"
        assert [(line, rest.split(" ")[1]) for line, _, rest in lines] == [
            (f"{start} position=1 exit_code=0", "outcome=text"),
            (f"{start} position=2 exit_code=0", "outcome=none"),
            (f"{start} position=3 exit_code=3", "outcome=none"),
        ]

    async def test_a_stopped_command_keeps_the_answers_that_were_complete(self, container, caplog):
        container.timeout = 2

        with caplog.at_level(logging.WARNING, logger="daiv.agent"):
            texts = await _texts(container, hook_plugin("demo", "echo kept", "sleep 30"))

        assert texts == ["kept\n"]
        assert _lines(caplog, logging.WARNING) == ["The SessionStart hook 2 of plugin 1 failed: no answer"]

    async def test_a_hook_that_ignores_being_stopped_is_killed(self, container):
        stubborn = {"command": "trap '' TERM; echo stubborn; sleep 30; sleep 30", "timeout": 1}

        assert await _texts(container, hook_plugin("demo", stubborn, "echo other")) == ["other\n"]

    async def test_a_child_that_ignores_being_stopped_is_killed_with_its_hook(self, container):
        child = """sh -c 'trap "" TERM; echo $$ >"$CLAUDE_PLUGIN_DATA/pid"; exec sleep 20' & wait"""

        await _run(container, hook_plugin("demo", {"command": child, "timeout": 1}))

        assert await asyncio.to_thread(_ends, _child(container))

    async def test_the_background_child_of_a_hook_that_ended_goes_on(self, container):
        await _run(container, hook_plugin("demo", 'sleep 20 & echo $! >"$CLAUDE_PLUGIN_DATA/pid"'))

        child = _child(container)
        try:
            assert not await asyncio.to_thread(_ends, child)
        finally:
            os.kill(child, signal.SIGKILL)

    async def test_a_matcher_that_stalls_counts_as_a_match(self, container, monkeypatch):
        monkeypatch.setattr("plugins.hooks.regex.search", _stall)

        assert await _texts(container, hook_plugin("demo", {"command": "echo ran", "matcher": "^x$"})) == ["ran\n"]

    async def test_only_hooks_that_match_the_source_run(self, container):
        plugin = hook_plugin(
            "demo", {"command": "echo a", "matcher": "startup|clear"}, {"command": "echo b", "matcher": "compact"}
        )

        [text] = await _texts(container, plugin, event=SessionStart("t", SessionSource.COMPACT))

        assert text == "b\n"

    async def test_nothing_is_sent_when_no_hook_matches(self, container):
        plugin = hook_plugin("demo", {"command": "echo a", "matcher": "compact"})

        outcome = await _run(container, plugin)

        assert (outcome.texts, outcome.asked, container.uploads) == ([], [plugin], [])


def _child(container) -> int:
    return int((container.workspace / ".plugins/data/1/pid").read_text())


def _ends(pid: int) -> bool:
    """Whether the process ends within a second. A zombie, which has no command line, has ended."""
    command_line = Path(f"/proc/{pid}/cmdline")
    for _ in range(20):
        try:
            if not command_line.read_bytes():
                return True
        except FileNotFoundError, ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def _stall(*args, **kwargs):
    raise TimeoutError


class TestData:
    async def test_a_plugins_folder_lasts_and_is_its_own(self, container):
        count = 'echo x >> "$CLAUDE_PLUGIN_DATA/count"; wc -l < "$CLAUDE_PLUGIN_DATA/count"'
        first, second = hook_plugin("a", count), hook_plugin("b", count, plugin_id=2)

        runs = [await _texts(container, first), await _texts(container, first, second)]

        assert [[text.strip() for text in run] for run in runs] == [["1"], ["2", "1"]]

    async def test_a_link_in_its_place_is_not_followed(self, container):
        repo = container.workspace / "repo"
        data = container.workspace / ".plugins/data"
        data.mkdir(parents=True)
        (data / "1").symlink_to(repo)

        await _texts(container, hook_plugin("demo", 'echo x > "$CLAUDE_PLUGIN_DATA/file"'))

        assert list(repo.iterdir()) == []
        assert (data / "1/file").read_text() == "x\n"


class TestLimits:
    async def test_each_text_and_all_together_are_cut_and_say_so(self, container):
        def letters(count: int) -> str:
            return f"head -c {count} /dev/zero | tr '\\0' x"

        [long] = await _texts(container, hook_plugin("demo", letters(12_000)))
        four = await _texts(container, hook_plugin("demo", *[letters(9_000)] * 4))

        assert (long.count("x"), "left out" in long) == (10_000, True)
        assert [text.count("x") for text in four] == [9_000, 9_000, 9_000, 3_000]
        assert ["left out" in text for text in four] == [False, False, False, True]

    async def test_a_lowered_setting_applies(self, container, monkeypatch):
        monkeypatch.setattr(settings, "MAX_HOOKS", 1)
        monkeypatch.setattr(settings, "HOOK_TEXT_MAX_CHARACTERS", 2)

        [text] = await _texts(container, hook_plugin("demo", "echo abc", "echo def"))

        assert text.startswith("ab\n[")

    @pytest.mark.parametrize(
        ("own", "limit"), [(None, 60), (5, 5), (0.2, 1), (600, 180)], ids=["none", "its-own", "short", "too-long"]
    )
    async def test_a_hooks_time_limit(self, container, own, limit):
        await _run(container, hook_plugin("demo", {"command": "true", "timeout": own}))

        assert f"\nhook 0 {limit} " in container.uploads[-1][1].decode()

    async def test_a_lowered_time_limit_applies(self, container, monkeypatch):
        monkeypatch.setattr(settings, "SESSION_START_HOOK_MAX_SECONDS", 1)

        assert await _texts(container, hook_plugin("demo", "sleep 5; echo late")) == []

    async def test_fifty_long_commands_fit(self, container):
        """All together they are longer than one argument of a program can be."""
        long = f"echo {'y' * 4000} | wc -c"

        assert len(await _texts(container, hook_plugin("demo", *[long] * 50))) == 50


class TestNeverStarted:
    @pytest.fixture(autouse=True)
    def _no_wait(self, monkeypatch):
        monkeypatch.setattr(HookRunner, "RETRY_SECONDS", 0)

    async def test_a_busy_sandbox_is_asked_again(self, container):
        container.busy = 4

        assert await _texts(container, hook_plugin("demo", "echo ran")) == ["ran\n"]
        assert len(container.commands) == 1

    async def test_a_sandbox_that_stays_busy_leaves_the_plugin_to_a_later_run(self, container, caplog, monkeypatch):
        monkeypatch.setattr(HookRunner, "BUSY_SECONDS", 0)
        container.busy = 100
        idle = hook_plugin("idle", {"command": "true", "matcher": "compact"}, plugin_id=2)

        outcome = await _run(container, hook_plugin("demo", "echo ran"), idle)

        assert (outcome.texts, outcome.asked) == ([], [idle])
        assert _lines(caplog, logging.ERROR) == [
            "The SessionStart hooks of the plugins [1] never started in run run-1: the sandbox stayed busy"
        ]

    @pytest.mark.parametrize(
        ("error", "may_have_run"),
        [
            (httpx.ReadTimeout("slow"), True),
            (status_error(500), True),
            (status_error(404), False),
            (httpx.ConnectError("refused"), False),
        ],
    )
    async def test_another_error_is_not_tried_again(self, container, caplog, error, may_have_run):
        container.error = error
        plugin = hook_plugin("demo", "echo secret-command")

        outcome = await _run(container, plugin)

        assert (outcome.texts, outcome.asked, len(container.uploads)) == ([], [plugin] if may_have_run else [], 2)
        assert [record.levelno for record in caplog.records] == [logging.ERROR]
        assert "secret-command" not in caplog.text

    async def test_a_sandbox_without_the_repository_starts_nothing(self, container, caplog):
        (container.workspace / "repo").rmdir()

        outcome = await _run(container, hook_plugin("demo", "echo ran"))

        assert (outcome.texts, outcome.asked) == ([], [])
        assert len(_lines(caplog, logging.ERROR)) == 1


def _stops(outcome) -> list[tuple[str, Stop, str]]:
    return [(stop.plugin.name, stop.stop, stop.reason) for stop in outcome.stops]


class TestPrompt:
    async def test_the_message_arrives_on_stdin_and_only_prompt_hooks_run(self, container):
        plugin = hook_plugin("demo", "echo session", prompt_hook("printf 'got '; cat", matcher="("))

        [text] = await _texts(container, plugin, event=MESSAGE)

        assert json.loads(text.removeprefix("got ")) == {
            "session_id": "thread-1",
            "transcript_path": "",
            "cwd": "/workspace/repo",
            "permission_mode": "default",
            "hook_event_name": "UserPromptSubmit",
            "prompt": "Use AKIA-secret",
        }

    async def test_text_has_no_source(self, container):
        [text] = (await _run(container, hook_plugin("demo", prompt_hook("echo hi")), event=MESSAGE)).texts

        assert (text["source"], text["text"]) == ("", "hi\n")

    async def test_each_stop_is_kept_and_logged_without_what_was_said(self, container, caplog):
        plugins = [
            hook_plugin("ends", prompt_hook("""echo '{"continue": false, "stopReason": "enough"}'""")),
            hook_plugin("blocks", prompt_hook("echo secret-reason >&2; exit 2"), plugin_id=2),
            hook_plugin("talks", prompt_hook("echo secret-text"), plugin_id=3),
            hook_plugin("fails", prompt_hook("exit 1", onFailure="block"), plugin_id=4),
        ]

        with caplog.at_level(logging.INFO, logger="daiv.agent"):
            outcome = await _run(container, *plugins, event=MESSAGE)

        assert _stops(outcome) == [
            ("ends", Stop.ENDED, "enough"),
            ("blocks", Stop.BLOCKED, "secret-reason"),
            ("fails", Stop.FAILED, ""),
        ]
        assert (outcome.decisive, outcome.blocks) == (outcome.stops[1], outcome.stops[1:])
        assert len(container.commands) == 1
        lines = _lines(caplog, logging.INFO)
        assert [line.rpartition("outcome=")[2] for line in lines] == ["ended", "blocked", "text", "blocked"]
        assert all(word not in caplog.text for word in ("secret", "enough"))

    @pytest.mark.parametrize("fields", [{}, {"onFailure": "block"}], ids=["goes-on", "blocks"])
    @pytest.mark.parametrize(
        "command",
        ["sleep 5", "exit 1", "echo '{not json}'", 'python3 "$CLAUDE_PLUGIN_ROOT/gone.py"', "sh /gone/check.sh"],
        ids=["timeout", "exit-1", "invalid-json", "python-no-script", "sh-no-script"],
    )
    async def test_a_hook_that_failed_blocks_only_when_it_asks_to(self, container, command, fields):
        outcome = await _run(container, hook_plugin("demo", prompt_hook(command, timeout=1, **fields)), event=MESSAGE)

        assert outcome.texts == []
        assert _stops(outcome) == ([("demo", Stop.FAILED, "")] if fields else [])

    async def test_a_lost_answer_is_a_failed_hook(self, container):
        container.error = httpx.ReadTimeout("slow")
        plugins = [
            hook_plugin("lenient", prompt_hook("true")),
            hook_plugin("strict", prompt_hook("true", onFailure="block"), plugin_id=2),
        ]

        outcome = await _run(container, *plugins, event=MESSAGE)

        assert (outcome.asked, _stops(outcome)) == (plugins, [("strict", Stop.FAILED, "")])

    @pytest.mark.parametrize(("own", "limit"), [(None, 30), (5, 5), (600, 30)], ids=["none", "its-own", "too-long"])
    async def test_a_hooks_time_limit(self, container, own, limit):
        await _run(container, hook_plugin("demo", prompt_hook("true", timeout=own)), event=MESSAGE)

        assert f"\nhook 0 {limit} " in container.uploads[-1][1].decode()

    @pytest.mark.parametrize("own", [None, 600])
    async def test_a_lowered_time_limit_applies(self, container, monkeypatch, own):
        monkeypatch.setattr(settings, "PROMPT_HOOK_MAX_SECONDS", 7)

        await _run(container, hook_plugin("demo", prompt_hook("true", timeout=own)), event=MESSAGE)

        assert "\nhook 0 7 " in container.uploads[-1][1].decode()
