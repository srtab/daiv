from __future__ import annotations

import pytest
from plugins.agents import PluginAgent
from plugins.manifest import Manifest, Part, PartKind

from tests.unit_tests.plugins.helpers import plugin_json, read, skill


def agent_of(frontmatter: str) -> PluginAgent:
    [part] = read({"agents/helper.md": f"---\ndescription: Helps\n{frontmatter}\n---\nBody\n"}).parts
    return part.agent


def problem_of(text: str) -> str:
    manifest = read({"agents/helper.md": text, "skills/one/SKILL.md": skill()})
    [skipped] = manifest.skipped
    assert (skipped.kind, skipped.name, skipped.path) == (PartKind.AGENT, "helper", "agents/helper.md")
    assert [part.name for part in manifest.parts] == ["repo:one"]
    return str(skipped.reason)


@pytest.mark.parametrize(
    ("frontmatter", "expected"),
    [
        ("name: helper", PluginAgent()),
        ("model:\ntools:\ndisallowedTools:", PluginAgent()),
        ("model: ' sonnet '", PluginAgent(model="sonnet")),
        ("model: [sonnet]", PluginAgent()),
        ("tools: ''", PluginAgent(tools=())),
        ("tools: Read, Grep,, Read", PluginAgent(tools=("Read", "Grep"))),
        ("tools: [Read, 'Glob, Grep']", PluginAgent(tools=("Read", "Glob", "Grep"))),
        (
            "tools: Bash(git add, git commit), Read, Bash(git",
            PluginAgent(tools=("Bash(git add, git commit)", "Read", "Bash(git")),
        ),
        ("disallowedTools: Bash(rm *), Write", PluginAgent(disallowed_tools=("Bash(rm *)", "Write"))),
    ],
)
def test_reads_the_model_and_the_tools(frontmatter, expected):
    assert agent_of(frontmatter) == expected


@pytest.mark.parametrize(
    ("frontmatter", "problem"),
    [
        ("name: helper", "“description” is missing"),
        ("description: ' '", "“description” is missing"),
        ("description: Helps\ntools: {Read: true}", "“tools” must be a list of strings"),
        ("description: Helps\ndisallowedTools: [1]", "“disallowedTools” must be a list of strings"),
        ('description: Helps\ntools: "Read\\0"', "“tools” has a value Claude Code doesn’t accept"),
        (f"description: Helps\ntools: [&a '{'x' * 9000}', *a]", "“tools” is longer than 16384 characters"),
        ("description: [", "Its frontmatter isn’t valid YAML"),
    ],
)
def test_skips_a_file_that_breaks_the_format_and_keeps_the_other_parts(frontmatter, problem):
    assert problem_of(f"---\n{frontmatter}\n---\nBody\n") == problem


def test_a_file_without_frontmatter_has_no_description():
    assert problem_of("# Helper\n") == "“description” is missing"


def test_the_fields_daiv_ignores_skip_nothing():
    fields = "skills: [a]\neffort: high\nmaxTurns: 3\nmemory: user\nbackground: true\nisolation: worktree"
    manifest = read({"agents/helper.md": f"---\ndescription: Helps\n{fields}\n---\nBody\n"})
    assert manifest.skipped == ()
    assert manifest.parts == (Part(PartKind.AGENT, "repo:helper", "agents/helper.md", "Helps", agent=PluginAgent()),)


def test_names_an_agent_by_its_frontmatter_else_by_its_file_and_may_share_a_skills_name():
    manifest = read(
        plugin_json()
        | {
            "skills/helper/SKILL.md": skill(),
            "agents/helper.md": skill(),
            "agents/a.md": skill(name="named"),
            "agents/review/security.md": skill(),
            "agents/z.md": skill(name="named"),
        }
    )
    assert [(part.kind.value, part.name) for part in manifest.parts] == [
        ("skill", "hookify:helper"),
        ("agent", "hookify:helper"),
        ("agent", "hookify:named"),
        ("agent", "hookify:review:security"),
    ]
    assert [str(part.reason) for part in manifest.skipped] == ["Another part is already named hookify:named"]
    assert [part.name for part in manifest.prompts] == ["hookify:helper"]


def test_a_stored_agent_reads_back_as_it_was():
    manifest = read({"agents/helper.md": skill(model="opus", tools="Read, Bash", disallowedTools="Bash")})
    again = Manifest.from_dict(manifest.as_dict())
    assert (again, again.digest) == (manifest, manifest.digest)
    assert "agent" not in read({"skills/one/SKILL.md": skill()}).parts[0].as_dict()
