import pytest
from skills.services import SkillService
from skills.storage import SkillArchive

pytestmark = pytest.mark.django_db


def test_a_zip_goes_with_the_last_skill_of_any_scope_that_holds_it(
    upload, admin_user, member_user, django_capture_on_commit_callbacks
):
    shared = upload()
    personal = upload(owner=member_user)
    assert personal.archive_digest == shared.archive_digest

    with django_capture_on_commit_callbacks(execute=True):
        SkillService(admin_user).delete(shared)
    assert not SkillArchive.is_missing(shared.archive_digest)

    with django_capture_on_commit_callbacks(execute=True):
        SkillService(member_user).delete(personal)
    assert SkillArchive.is_missing(shared.archive_digest)


def test_a_deleted_accounts_own_skills_take_their_zips_and_shared_ones_stay(
    upload, admin_user, member_user, django_capture_on_commit_callbacks
):
    shared = upload()
    own = upload("other", owner=member_user)

    with django_capture_on_commit_callbacks(execute=True):
        member_user.delete()
        admin_user.delete()

    assert SkillArchive.is_missing(own.archive_digest)
    shared.refresh_from_db()
    assert (shared.uploaded_by, SkillArchive.is_missing(shared.archive_digest)) == (None, False)
