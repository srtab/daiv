from __future__ import annotations

import pytest
from skills.filters import SkillFilter


@pytest.mark.parametrize(
    ("params", "cleaned"),
    [
        ({"q": " Threat ", "status": "shadowed", "owner": "7"}, ("Threat", "shadowed", "7")),
        ({"status": "on_demand", "owner": "8"}, ("", "", "")),
        ({}, ("", "", "")),
    ],
)
def test_an_unknown_value_is_ignored(params, cleaned):
    skill_filter = SkillFilter(params, owners=[("me", "You"), ("7", "Ana")])

    assert tuple(skill_filter.cleaned(name) for name in SkillFilter.PARAMS) == cleaned
    assert skill_filter.is_active is any(cleaned)
