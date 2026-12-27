from __future__ import annotations

import pytest
from plugins.manifest import Manifest, Part, PartKind
from plugins.mcp_servers import PluginMcpServer
from plugins.pages import VersionPage
from plugins.sources import GitSource


def page(*parts: Part) -> VersionPage:
    return VersionPage(Manifest(name="x", parts=parts), GitSource(url="https://example.com/p"), "a" * 40)


SKILL = Part(PartKind.SKILL, "x:a", description="d" * 3957)
COMMAND = Part(PartKind.COMMAND, "x:b")
HIDDEN = Part(PartKind.SKILL, "x:c", hidden_from_model=True)
SERVER = Part(PartKind.MCP_SERVER, "docs", server=PluginMcpServer("http", "https://mcp.example.com/mcp"))


@pytest.mark.parametrize(
    ("parts", "counts", "label"),
    [
        ((SKILL,), "1 skill", "1 skill"),
        ((SKILL, HIDDEN), "2 skills", "2 skills"),
        ((SKILL, COMMAND), "1 skill · 1 command", "2 parts"),
        ((SERVER,), "1 MCP server", "1 MCP server"),
        ((SKILL, SERVER), "1 skill · 1 MCP server", "2 parts"),
        ((), "", "0 parts"),
    ],
)
def test_counts_the_parts(parts, counts, label):
    assert page(*parts).counts_line == counts
    assert page(*parts).parts_label == label


@pytest.mark.parametrize(
    ("parts", "line"),
    [
        ((SKILL,), "Its skills add about 1,000 tokens to every request while on"),
        ((COMMAND,), "Its skills add under 100 tokens to every request while on"),
        ((SKILL, SERVER), "Its skills add about 1,000 tokens to every request while on, plus its MCP servers’ tools"),
        ((COMMAND, SERVER), "Its skills add under 100 tokens to every request while on, plus its MCP servers’ tools"),
        ((SERVER,), ""),
        ((HIDDEN,), ""),
        ((), ""),
    ],
)
def test_says_what_the_listed_parts_cost(parts, line):
    assert page(*parts).tokens_line == line


def test_opens_the_group_a_tab_names_else_the_first():
    both = page(SKILL, COMMAND)
    assert both.group("command").kind == PartKind.COMMAND
    assert both.group("nope").kind == PartKind.SKILL
    assert page().group("skill") is None
