from __future__ import annotations

import logging
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from plugins.agents import PluginAgent
from plugins.runs import RunPlugin
from plugins.user_config import UserConfig

from automation.agent.constants import EXPLORE_MODEL_NAME
from automation.agent.plugin_agents import AgentModels, AgentTools, PluginSubagents
from core.model_choice import ModelChoice
from tests.unit_tests.plugins.helpers import plugin_json, read, skill

ENTRY = {"fixture:helper": ModelChoice(model="fake:entry")}


@pytest.mark.parametrize(
    ("asked", "specs"),
    [
        ("sonnet", ("fake:default",)),
        ("Sonnet", ("fake:default",)),
        ("opus", ("fake:max",)),
        ("fable", ("fake:max",)),
        ("haiku", (EXPLORE_MODEL_NAME,)),
        ("inherit", ()),
        ("", ()),
        ("claude-sonnet-5-5", ()),
    ],
)
def test_an_alias_stands_for_a_configured_model_and_anything_else_for_the_runs(asked, specs):
    models = AgentModels(default="fake:default", max="fake:max")
    assert models.specs("fixture:helper", asked) == specs
    assert replace(models, entries=ENTRY).specs("fixture:helper", asked) == ("fake:entry", *specs)


def test_haiku_stands_for_the_explore_subagents_model():
    models = AgentModels(entries={"explore": ModelChoice(model="fake:explore")})
    assert models.specs("fixture:helper", "haiku") == ("fake:explore", EXPLORE_MODEL_NAME)


def test_an_alias_whose_model_is_not_set_stands_for_the_runs():
    assert AgentModels().specs("fixture:helper", "sonnet") == ()


DOCS = "mcp__plugin_fixture_docs__"


@pytest.mark.parametrize(
    ("tools", "disallowed", "allowed", "refused"),
    [
        (("Read", "Grep"), (), {"read_file", "ls", "grep"}, {"glob", "bash", "gitlab", "tool_search"}),
        (("Read", "Agent", "Task", "Skill", "LSP", "Bash(git *)"), (), {"read_file", "ls"}, {"bash", "task", "skill"}),
        (("Read", "Bash"), ("Bash",), {"read_file", "ls"}, {"bash"}),
        ((), (), set(), {"read_file"}),
        (("*",), ("Write",), {"read_file", "gitlab", "rt_search"}, {"write_file"}),
        (None, ("Bash(rm *)",), {"read_file", "gitlab", "rt_search", f"{DOCS}read"}, {"bash"}),
        ((f"{DOCS}read",), (), {f"{DOCS}read"}, {f"{DOCS}list", "rt_search"}),
        ((f"{DOCS}*",), (), {f"{DOCS}read", f"{DOCS}list"}, {"mcp__plugin_fixture_other__read", "rt_search"}),
        ((f"{DOCS}*",), (f"{DOCS}list",), {f"{DOCS}read"}, {f"{DOCS}list"}),
        ((f"{DOCS}read",), (f"{DOCS}*",), set(), {f"{DOCS}read"}),
        (None, ("mcp__plugin_fixture_docs",), {"rt_search", "mcp__plugin_fixture_docs2__read"}, {f"{DOCS}read"}),
        (("mcp__plugin_fixture_docs",), (), set(), {f"{DOCS}read"}),
    ],
)
def test_allows_only_what_tools_names_and_disallowed_tools_does_not(tools, disallowed, allowed, refused):
    agent_tools = AgentTools(PluginAgent(tools=tools, disallowed_tools=disallowed))
    assert {name for name in allowed | refused if agent_tools.allows(name)} == allowed


def test_each_other_claude_code_tool_has_one_daiv_tool():
    names = ["Write", "Edit", "MultiEdit", "Glob", "Grep", "Bash", "WebSearch", "WebFetch", "TodoWrite"]
    assert [AgentTools(PluginAgent(tools=(name,))).named for name in names] == [
        ["write_file"],
        ["edit_file"],
        ["edit_file"],
        ["glob"],
        ["grep"],
        ["bash"],
        ["web_search"],
        ["web_fetch"],
        ["write_todos"],
    ]


def test_withholding_every_mcp_tool_covers_the_servers_that_are_not_a_plugins():
    tools = [SimpleNamespace(name=name) for name in ("rt_search", f"{DOCS}read")]
    assert AgentTools(PluginAgent(disallowed_tools=("mcp__*",))).only_mcp(tools) == []
    assert AgentTools(PluginAgent()).only_mcp(tools) == tools


def test_a_withheld_name_daiv_lacks_is_told_apart_from_one_it_withholds():
    disallowed = ("mcp__github", "Bash(rm *)", "mcp__plugin_fixture_docs", "mcp__*", "Write Edit")
    assert AgentTools(PluginAgent(disallowed_tools=disallowed)).unmapped == ["mcp__github", "Write Edit"]


def test_tells_what_it_names_from_what_daiv_lacks():
    tools = AgentTools(
        PluginAgent(
            tools=("Read", "LSP", "Bash", "Bash(git *)", f"{DOCS}*", "mcp__plugin_fixture_docs", "mcp__github__get"),
            disallowed_tools=("Bash", "Agent"),
        )
    )
    assert (tools.named, tools.withheld, tools.unmapped) == (
        ["read_file", "ls", f"{DOCS}*"],
        ["bash"],
        ["LSP", "Bash(git *)", "mcp__plugin_fixture_docs", "mcp__github__get", "Agent"],
    )


OPTIONS = {
    "region": {"type": "string", "title": "Region", "description": "Where"},
    "token": {"type": "string", "title": "Token", "description": "Signs in", "sensitive": True},
}
TEXT = """---
description: |
  Helps
  with things
---
Run ${CLAUDE_PLUGIN_ROOT}/scripts/run.py in ${user_config.region} from ${HOME} with ${user_config.token}.
"""


def _plugin(files: dict[str, str], name: str = "fixture") -> RunPlugin:
    config = UserConfig(OPTIONS, {"region": "eu", "token": "s3cret"})
    manifest = read(plugin_json(name=name, userConfig=OPTIONS) | files)
    return RunPlugin(name, "a" * 96, manifest, config=config)


def _backend(**contents: bytes | None) -> Mock:
    async def download(paths):
        found = [contents.get(path.rpartition("/")[2].removesuffix(".md")) for path in paths]
        return [Mock(error=None if content else "file_not_found", content=content) for content in found]

    return Mock(adownload_files=AsyncMock(side_effect=download))


async def test_fills_the_plugins_variables_in_the_prompt():
    backend = _backend(helper=TEXT.encode())
    subagents = PluginSubagents([_plugin({"agents/helper.md": TEXT})])

    [(subagent, prompt)] = await subagents.aload(backend)

    assert (subagent.name, subagent.description) == ("fixture:helper", "Helps with things")
    assert prompt.startswith("Run /workspace/plugins/fixture/scripts/run.py in eu from ${HOME} with ")
    assert "s3cret" not in prompt
    assert "description:" not in prompt
    backend.adownload_files.assert_awaited_once_with(["/workspace/plugins/fixture/agents/helper.md"])
    assert subagents.lines == ["- fixture:helper: Helps with things"]


async def test_one_whose_file_cannot_be_read_costs_only_itself(caplog):
    subagents = PluginSubagents([_plugin({"agents/helper.md": skill(), "agents/gone.md": skill()})])

    with caplog.at_level(logging.ERROR, logger="daiv.agent"):
        loaded = await subagents.aload(_backend(helper=b"Body"))

    assert [subagent.name for subagent, _prompt in loaded] == ["fixture:helper"]
    assert subagents.names == {"fixture:helper", "fixture:gone"}
    assert "fixture:gone" in caplog.text


async def test_a_sandbox_that_fails_costs_the_plugin_agents_and_not_the_run(caplog):
    backend = Mock(adownload_files=AsyncMock(side_effect=TimeoutError("sandbox")))

    with caplog.at_level(logging.ERROR, logger="daiv.agent"):
        assert await PluginSubagents([_plugin({"agents/helper.md": skill()})]).aload(backend) == []

    assert [(record.levelno, record.exc_info is not None) for record in caplog.records] == [(logging.ERROR, True)]


async def test_a_run_without_plugin_agents_asks_its_workspace_for_nothing():
    backend = _backend()
    assert await PluginSubagents([_plugin({"skills/one/SKILL.md": skill()})]).aload(backend) == []
    backend.adownload_files.assert_not_awaited()
