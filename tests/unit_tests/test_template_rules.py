"""Repository-wide guard: DAIV's templates hold none of the mistakes ``template_rules.py`` describes."""

from __future__ import annotations

import pytest

from tests.unit_tests.template_rules import RULES, TemplateRule
from tests.unit_tests.test_template_comments import DAIV_DIR, iter_template_files

each_rule = pytest.mark.parametrize("rule", RULES, ids=lambda rule: rule.name)


def uses(rule: TemplateRule) -> set[str]:
    return {
        f"{path.relative_to(DAIV_DIR)}: {text}"
        for path in iter_template_files()
        if path.suffix in rule.suffixes
        for text in rule.find(path.read_text(encoding="utf-8"))
    }


@each_rule
def test_the_rule_tells_the_mistake_from_the_fix(rule: TemplateRule):
    missed = [source for source in rule.flags if not list(rule.find(source))]
    refused = [source for source in rule.allows if list(rule.find(source))]

    assert rule.flags, f"{rule.name} has no example of the mistake"
    assert not missed, f"{rule.name} does not see: {missed}"
    assert not refused, f"{rule.name} refuses: {refused}"


@each_rule
def test_the_templates_follow_the_rule(rule: TemplateRule):
    offences = uses(rule) - rule.reviewed.keys()

    assert not offences, f"{rule.name}: {rule.remedy}\n" + "\n".join(sorted(offences))


@each_rule
def test_every_reviewed_use_still_exists(rule: TemplateRule):
    stale = rule.reviewed.keys() - uses(rule)

    assert not stale, f"{rule.name}: drop these from `reviewed`, nothing there needs it any more: {sorted(stale)}"
