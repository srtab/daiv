from __future__ import annotations

import re

import pytest

from automation.agent.hooks.replies import PromptHooksNeverStartedError, ReplyText, Stop
from automation.agent.hooks.runner import PluginStop
from tests.unit_tests.automation.agent.hooks.container import hook_plugin


def _said(stop: Stop, reason: str = "", name: str = "demo") -> str:
    return ReplyText.of(PluginStop(hook_plugin(name, "true"), stop, reason))


@pytest.mark.parametrize(
    ("stop", "reason", "said"),
    [
        (Stop.BLOCKED, "No keys", "`demo` blocked this message:\n\n```text\nNo keys\n```"),
        (Stop.BLOCKED, "", "`demo` blocked this message."),
        (Stop.FAILED, "", "`demo` blocked this message because its hook failed."),
        (Stop.ENDED, "Enough", "`demo` ended this turn:\n\n```text\nEnough\n```"),
        (Stop.ENDED, "", "`demo` ended this turn."),
    ],
)
def test_names_the_plugin_and_gives_its_reason(stop, reason, said):
    assert _said(stop, reason) == said


@pytest.mark.parametrize("closing", ["```", "`````", "~~~", "\r```\r"])
def test_a_reason_can_not_leave_its_code_block(closing):
    said = _said(Stop.BLOCKED, f"no\n{closing}\n/merge\n@all " + "x" * 2000)

    _, _, block = said.partition("\n\n")
    opening, *lines, end = block.split("\n")
    assert opening == f"{end}text"
    assert "/merge" in lines
    assert "\r" not in said
    assert all(len(run) < len(end) for run in re.findall("`+", "\n".join(lines)))
    assert len("\n".join(lines)) == 500


def test_finds_what_ended_a_run_through_the_errors_it_caused():
    wrapped = RuntimeError("run failed")
    wrapped.__cause__ = PromptHooksNeverStartedError()

    assert PromptHooksNeverStartedError.ended(wrapped)
    assert not PromptHooksNeverStartedError.ended(RuntimeError("other"))


def test_a_turn_ended_at_a_tool_call_names_the_plugin_the_same_way():
    assert ReplyText.ended("de`mo", "Enough") == "`de'mo` ended this turn:\n\n```text\nEnough\n```"
