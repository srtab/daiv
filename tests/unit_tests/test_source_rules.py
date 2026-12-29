"""Repository-wide guard: DAIV's Python source holds none of the mistakes ``source_rules.py`` describes."""

from __future__ import annotations

import ast
from functools import cache
from pathlib import Path

import pytest

from tests.unit_tests.source_rules import RULES, SourceRule

DAIV_DIR = Path(__file__).resolve().parents[2] / "daiv"

each_rule = pytest.mark.parametrize("rule", RULES, ids=lambda rule: rule.name)


@cache
def parsed_modules() -> dict[str, ast.Module]:
    """Every module but the migrations, which are history: they keep the code of the day they were written."""
    paths = (path for path in sorted(DAIV_DIR.rglob("*.py")) if "migrations" not in path.parts)
    return {str(path.relative_to(DAIV_DIR)): ast.parse(path.read_text(encoding="utf-8")) for path in paths}


@cache
def uses(rule: SourceRule) -> dict[str, list[int]]:
    """Where the repository does what ``rule`` flags: ``path::function`` and the lines there."""
    found: dict[str, list[int]] = {}
    for path, tree in parsed_modules().items():
        lines = [getattr(node, "lineno", 0) for node in rule.find(tree)]
        for line in lines:
            found.setdefault(f"{path}::{scope_at(tree, line)}", []).append(line)
    return found


def scope_at(tree: ast.Module, line: int) -> str:
    """The innermost function or class holding ``line``: unlike the line, it survives edits above it."""
    scopes = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        and node.lineno <= line <= (node.end_lineno or node.lineno)
    ]
    return max(scopes, key=lambda node: node.lineno).name if scopes else "<module>"


@each_rule
def test_the_rule_tells_the_mistake_from_the_fix(rule: SourceRule):
    missed = [source for source in rule.flags if not list(rule.find(ast.parse(source)))]
    refused = [source for source in rule.allows if list(rule.find(ast.parse(source)))]

    assert rule.flags, f"{rule.name} has no example of the mistake"
    assert not missed, f"{rule.name} does not see: {missed}"
    assert not refused, f"{rule.name} refuses: {refused}"


@each_rule
def test_the_repository_follows_the_rule(rule: SourceRule):
    offences = [
        f"daiv/{place.partition('::')[0]}:{line} (in {place.partition('::')[2]})"
        for place, lines in uses(rule).items()
        if place not in rule.reviewed
        for line in lines
    ]

    assert not offences, f"{rule.name}: {rule.remedy}\n" + "\n".join(offences)


@each_rule
def test_every_reviewed_use_still_exists(rule: SourceRule):
    stale = rule.reviewed.keys() - uses(rule).keys()

    assert not stale, f"{rule.name}: drop these from `reviewed`, nothing there needs it any more: {sorted(stale)}"


def test_the_scan_reaches_the_code():
    assert len(parsed_modules()) > 300
