from __future__ import annotations

import pytest
from skills.catalog import SkillCatalog, SkillOrigin
from skills.load_problems import DisabledByAdmin, LoadProblem
from skills.models import DisabledBuiltinSkill, Skill

from core.models import LoadStatus
from tests.unit_tests.conftest import write_skill

pytestmark = pytest.mark.django_db


def _problem(origin: SkillOrigin) -> LoadProblem | None:
    catalog = SkillCatalog.for_user(None)
    return LoadProblem.of(next(skill for skill in catalog.entries if skill.origin == origin), catalog)


@pytest.fixture
def builtin_plan(skill_roots) -> None:
    write_skill(skill_roots[0], "plan", "built-in")


@pytest.fixture
def builtin_init(skill_roots) -> None:
    write_skill(skill_roots[0], "init", "built-in")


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


@pytest.mark.parametrize("owner", ["", "Ana <b>"])
@pytest.mark.parametrize(("root", "who"), [(0, "DAIV has a built-in skill"), (1, "Everyone has a skill")])
def test_a_personal_skill_says_who_has_its_name_and_only_its_owner_what_to_do(
    skill_roots, member_user, upload, root, who, owner
):
    write_skill(skill_roots[root], "notes", "x")
    upload("notes", owner=member_user)
    catalog = SkillCatalog.for_user(member_user.pk)
    [mine] = [skill for skill in catalog.entries if skill.origin == SkillOrigin.PERSONAL]

    problem = LoadProblem.of(mine, catalog, owner=owner)

    assert problem.is_shadowed
    assert problem.reason == f"Doesn’t load: {who[0].lower() if root else who[0]}{who[1:]} with this name."
    if owner:
        assert problem.notice == f"{who} named <code>notes</code>, so Ana &lt;b&gt;’s doesn’t load."
    else:
        assert problem.notice == (
            f"{who} named <code>notes</code>, so yours doesn’t load. To use yours, rename it and upload it again."
        )


def test_a_lost_personal_skill_names_nothing_that_loads_instead(
    skill_roots, admin_user, member_user, upload, lose_files
):
    upload("notes", owner=admin_user, description="the admin's own")
    lost = upload("notes", owner=member_user)
    lose_files(lost)
    catalog = SkillCatalog.for_page(admin_user)
    [skill] = [skill for skill in catalog.entries if skill.skill_id == lost.pk]

    problem = LoadProblem.of(skill, catalog, owner="Ana")

    assert problem.reason == "Doesn’t load: its files are missing."
    assert problem.notice == "This skill’s files are missing, so no run loads it."


def _disabled_by_admin(viewer, origin: SkillOrigin) -> DisabledByAdmin | None:
    catalog = SkillCatalog.for_page(viewer)
    return DisabledByAdmin.of(next(skill for skill in catalog.entries if skill.origin == origin), catalog, viewer)


def test_a_member_reads_who_disabled_a_shared_skill_and_what_loads_instead(
    builtin_init, admin_user, member_user, skill_roots, upload
):
    upload("init")
    Skill.objects.update(status=LoadStatus.DISABLED)

    assert _disabled_by_admin(member_user, SkillOrigin.UPLOADED).notice == (
        "An admin disabled this skill. Runs load DAIV’s built-in <code>init</code> instead."
    )
    assert _disabled_by_admin(member_user, SkillOrigin.BUILTIN) is None
    assert _disabled_by_admin(admin_user, SkillOrigin.UPLOADED) is None

    DisabledBuiltinSkill.objects.create(name="init")

    for origin in (SkillOrigin.UPLOADED, SkillOrigin.BUILTIN):
        assert _disabled_by_admin(member_user, origin).notice == (
            "An admin disabled this skill for everyone, so no run loads it."
        )


def test_no_admin_disabled_a_person_s_own_skill(skill_roots, member_user, upload):
    upload("notes", owner=member_user)
    Skill.objects.update(status=LoadStatus.DISABLED)

    assert _disabled_by_admin(member_user, SkillOrigin.PERSONAL) is None
