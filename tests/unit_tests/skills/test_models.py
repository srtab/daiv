from __future__ import annotations

import uuid

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import Http404

import pytest
from skills.models import DisabledBuiltinSkill, Skill, SkillInvocation, SkillScope


@pytest.mark.django_db
def test_skill_invocation_persists_and_defaults_timestamps():
    inv = SkillInvocation.objects.create(
        name="code-review", source=SkillInvocation.Source.BUILTIN, repo_slug="org/repo", thread_id=uuid.uuid4()
    )
    assert inv.pk is not None
    assert inv.created is not None
    assert inv.modified is not None
    assert inv.source == "builtin"
    assert str(inv) == f"code-review (builtin) @ {inv.created:%Y-%m-%d %H:%M}"


def test_skill_invocation_source_choices():
    assert set(SkillInvocation.Source.values) == {"builtin", "global", "repo", "plugin", "personal", "mounted"}


def _skill(name="demo", **fields) -> Skill:
    return Skill.objects.create(name=name, size_bytes=1, file_count=1, **fields)


@pytest.mark.django_db
def test_a_name_is_taken_once_for_everyone_and_once_per_person(admin_user, member_user):
    _skill()
    _skill(scope=SkillScope.USER, user=admin_user)
    _skill(scope=SkillScope.USER, user=member_user)

    for taken in ({}, {"scope": SkillScope.USER, "user": member_user}):
        with pytest.raises(IntegrityError), transaction.atomic():
            _skill(**taken)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "shape",
    ["shared-with-owner", "personal-without-owner", "unknown-status", "shared-with-a-model", "shared-with-a-level"],
)
def test_a_row_that_fits_neither_scope_or_no_status_is_refused(shape, member_user):
    fields = {
        "shared-with-owner": {"user": member_user},
        "personal-without-owner": {"scope": SkillScope.USER},
        "unknown-status": {"status": "held"},
        "shared-with-a-model": {"model": "openai:gpt-5.4"},
        "shared-with-a-level": {"thinking_level": "low"},
    }[shape]

    with pytest.raises(IntegrityError), transaction.atomic():
        _skill(**fields)


@pytest.mark.django_db
def test_shared_leaves_out_personal_skills(member_user):
    shared = _skill()
    _skill(scope=SkillScope.USER, user=member_user)

    assert list(Skill.objects.shared()) == [shared]


@pytest.mark.django_db
def test_who_may_open_and_who_may_change_a_skill(admin_user, member_user, other_user):
    shared = _skill("shared")
    own = _skill("own", scope=SkillScope.USER, user=member_user)

    def answer(get, user, skill) -> int:
        try:
            get(user, skill.pk)
        except Http404:
            return 404
        except PermissionDenied:
            return 403
        return 200

    readers = [admin_user, member_user, other_user]
    assert [answer(Skill.objects.visible_get, user, shared) for user in readers] == [200, 200, 200]
    assert [answer(Skill.objects.owned_get, user, shared) for user in readers] == [200, 403, 403]
    assert [answer(Skill.objects.visible_get, user, own) for user in readers] == [200, 200, 404]
    assert [answer(Skill.objects.owned_get, user, own) for user in readers] == [403, 200, 404]


@pytest.mark.django_db
def test_nobody_has_no_skill_of_their_own(member_user):
    _skill("shared")
    _skill("own", scope=SkillScope.USER, user=member_user)

    assert {skill.name for skill in Skill.objects.available_to(None)} == {"shared"}
    assert {skill.name for skill in Skill.objects.available_to(member_user.pk)} == {"own", "shared"}


@pytest.mark.django_db
def test_a_use_outlives_its_skill():
    skill = _skill()
    use = SkillInvocation.objects.create(
        name="demo", source=SkillInvocation.Source.GLOBAL, repo_slug="r", thread_id=uuid.uuid4(), skill=skill
    )

    skill.delete()

    use.refresh_from_db()
    assert use.skill is None


@pytest.mark.django_db
def test_the_database_refuses_to_disable_the_built_in_plan():
    with pytest.raises(IntegrityError), transaction.atomic():
        DisabledBuiltinSkill.objects.create(name="plan")


@pytest.mark.django_db
def test_a_built_in_skill_stays_disabled_once_the_admins_account_is_gone(admin_user):
    disabled = DisabledBuiltinSkill.objects.create(name="init", disabled_by=admin_user)

    admin_user.delete()

    disabled.refresh_from_db()
    assert disabled.disabled_by is None
