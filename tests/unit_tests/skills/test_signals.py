from __future__ import annotations

import pytest
from skills.models import Skill, SkillScope
from skills.services import SkillService
from skills.storage import SkillArchive

pytestmark = pytest.mark.django_db


def _personal(shared: Skill, owner) -> Skill:
    return Skill.objects.create(
        name=shared.name,
        scope=SkillScope.USER,
        user=owner,
        archive_digest=shared.archive_digest,
        size_bytes=1,
        file_count=1,
    )


def test_a_zip_goes_with_the_last_skill_of_any_scope_that_holds_it(
    upload, admin_user, member_user, django_capture_on_commit_callbacks
):
    shared = upload()
    personal = _personal(shared, member_user)

    with django_capture_on_commit_callbacks(execute=True):
        SkillService(admin_user).delete(shared)
    assert not SkillArchive.is_missing(shared.archive_digest)

    with django_capture_on_commit_callbacks(execute=True):
        personal.delete()
    assert SkillArchive.is_missing(shared.archive_digest)


def test_a_deleted_accounts_own_skills_take_their_zips_and_shared_ones_stay(
    upload, admin_user, member_user, django_capture_on_commit_callbacks
):
    shared = upload()
    own = upload("other")
    Skill.objects.filter(pk=own.pk).update(scope=SkillScope.USER, user=member_user)

    with django_capture_on_commit_callbacks(execute=True):
        member_user.delete()
        admin_user.delete()

    assert SkillArchive.is_missing(own.archive_digest)
    shared.refresh_from_db()
    assert (shared.uploaded_by, SkillArchive.is_missing(shared.archive_digest)) == (None, False)
