from __future__ import annotations

import pytest
from skills.catalog import SkillCatalog, SkillOrigin
from skills.load_problems import LoadProblem
from skills.models import Skill

from core.models import LoadStatus
from tests.unit_tests.conftest import write_skill

pytestmark = pytest.mark.django_db


def _problem(origin: SkillOrigin) -> LoadProblem | None:
    catalog = SkillCatalog.for_user(None)
    return LoadProblem.of(next(skill for skill in catalog.entries if skill.origin == origin), catalog)


@pytest.fixture
def builtin_plan(skill_roots) -> None:
    write_skill(skill_roots[0], "plan", "built-in")


def test_a_skill_that_loads_has_none(builtin_plan):
    assert _problem(SkillOrigin.BUILTIN) is None


def test_a_disabled_skill_has_none(builtin_plan, upload):
    upload("plan")
    Skill.objects.update(status=LoadStatus.DISABLED)

    assert _problem(SkillOrigin.UPLOADED) is None
    assert _problem(SkillOrigin.BUILTIN) is None


def test_a_built_in_skill_loads_again_once_the_upload_over_it_is_gone(builtin_plan, upload):
    upload("plan")

    problem = _problem(SkillOrigin.BUILTIN)

    assert problem.is_shadowed
    assert problem.reason == "Doesn’t load: an admin’s skill replaces it."
    assert problem.notice == (
        "An admin’s skill named <code>plan</code> replaces this one. It loads again if that one is disabled or deleted."
    )


def test_a_built_in_skill_behind_a_mounted_one_too_promises_no_return(builtin_plan, skill_roots, upload):
    write_skill(skill_roots[1], "plan", "mounted")
    upload("plan")

    assert _problem(SkillOrigin.BUILTIN).notice == "An admin’s skill named <code>plan</code> replaces this one."


def test_a_built_in_skill_a_mounted_one_replaces_says_who_can_remove_it(builtin_plan, skill_roots):
    write_skill(skill_roots[1], "plan", "mounted")

    problem = _problem(SkillOrigin.BUILTIN)

    assert problem.reason == "Doesn’t load: the one installed on the server replaces it."
    assert problem.notice == (
        "The <code>plan</code> installed on the server replaces this one. Only whoever runs the server can remove it."
    )


@pytest.mark.parametrize(
    ("root", "instead"),
    [
        (0, " Runs load DAIV’s built-in <code>plan</code> instead."),
        (1, " Runs load the <code>plan</code> installed on the server instead."),
        (None, ""),
    ],
)
def test_an_upload_without_its_files_names_what_loads_instead(skill_roots, upload, lose_files, root, instead):
    if root is not None:
        write_skill(skill_roots[root], "plan", "x")
    lose_files(upload("plan"))

    problem = _problem(SkillOrigin.UPLOADED)

    assert not problem.is_shadowed
    assert problem.reason == "Doesn’t load: its files are missing."
    assert problem.notice == f"This skill’s files are missing, so no run loads it.{instead}"
