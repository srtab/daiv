from __future__ import annotations

import uuid

from django.db import IntegrityError, transaction

import pytest
from skills.models import Skill, SkillInvocation, SkillScope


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
@pytest.mark.parametrize("shape", ["shared-with-owner", "personal-without-owner", "unknown-status"])
def test_a_row_that_fits_neither_scope_or_no_status_is_refused(shape, member_user):
    fields = {
        "shared-with-owner": {"user": member_user},
        "personal-without-owner": {"scope": SkillScope.USER},
        "unknown-status": {"status": "held"},
    }[shape]

    with pytest.raises(IntegrityError), transaction.atomic():
        _skill(**fields)


@pytest.mark.django_db
def test_shared_leaves_out_personal_skills(member_user):
    shared = _skill()
    _skill(scope=SkillScope.USER, user=member_user)

    assert list(Skill.objects.shared()) == [shared]


@pytest.mark.django_db
def test_a_use_outlives_its_skill():
    skill = _skill()
    use = SkillInvocation.objects.create(
        name="demo", source=SkillInvocation.Source.GLOBAL, repo_slug="r", thread_id=uuid.uuid4(), skill=skill
    )

    skill.delete()

    use.refresh_from_db()
    assert use.skill is None
