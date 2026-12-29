from __future__ import annotations

from datetime import datetime

from django.utils import timezone

import pytest
from skills.catalog import SkillCatalog
from skills.models import DisabledBuiltinSkill, Skill
from skills.uploads import PersonalUpload, SharedUpload, UploadNotice

from tests.unit_tests.conftest import write_skill

pytestmark = pytest.mark.django_db

FOR_EVERYONE = "This replaces <code>plan</code> for everyone"
RENAME = "To use yours, rename its folder and the name in SKILL.md, then zip it again."
BUILTIN_FIRST = f"DAIV has a built-in skill named <code>plan</code>, and built-in skills come first. {RENAME}"
EVERYONE_FIRST = f"Everyone has a skill named <code>plan</code>, and skills for everyone come first. {RENAME}"


def _shared(viewer) -> SharedUpload:
    return SharedUpload("plan", viewer, SkillCatalog.for_page(viewer))


def _personal(viewer) -> PersonalUpload:
    return PersonalUpload("plan", viewer, SkillCatalog.for_page(viewer))


def _dated(year: int, month: int, day: int) -> datetime:
    return timezone.make_aware(datetime(year, month, day, 12))


class TestSharedUpload:
    def test_a_free_name_changes_nothing(self, admin_user, skill_roots, upload):
        upload("other")

        assert (_shared(admin_user).notices, _shared(admin_user).button) == ([], "Upload")

    @pytest.mark.parametrize(
        ("roots", "title", "body"),
        [
            (
                (0,),
                "This replaces DAIV’s own <code>plan</code> for everyone",
                "The built-in one loads again if you disable or delete yours.",
            ),
            (
                (1,),
                FOR_EVERYONE,
                "The current one is installed on the server. It loads again if you disable or delete yours.",
            ),
            (
                (0, 1),
                FOR_EVERYONE,
                "The current one is installed on the server. It loads again if you disable or delete yours.",
            ),
        ],
    )
    def test_names_the_skill_it_loads_in_place_of(self, admin_user, skill_roots, roots, title, body):
        for root in roots:
            write_skill(skill_roots[root], "plan", "x")

        effect = _shared(admin_user)

        assert (effect.notices, effect.button) == ([UploadNotice(title, body)], "Replace for everyone")

    def test_a_disabled_built_in_skill_stays_so(self, admin_user, skill_roots):
        write_skill(skill_roots[0], "init", "x")
        DisabledBuiltinSkill.objects.create(name="init")

        upload = SharedUpload("init", admin_user, SkillCatalog.for_page(admin_user))
        [notice] = upload.notices

        assert notice.title == "This replaces DAIV’s own <code>init</code> for everyone"
        assert notice.body == "The built-in one is disabled, and stays so."
        assert upload.button == "Replace for everyone"

    def test_an_upload_comes_before_the_others_with_its_admin_and_date(self, admin_user, skill_roots, upload):
        for root in skill_roots:
            write_skill(root, "plan", "x")
        skill = upload("plan")
        admin_user.name = "Ana {Reis}"
        admin_user.save()
        Skill.objects.update(uploaded_at=_dated(2026, 3, 4))

        effect = _shared(admin_user)

        assert effect.current == skill
        assert effect.notices == [
            UploadNotice(
                FOR_EVERYONE,
                "Ana {Reis} uploaded the current version on Mar 4, 2026. The new one keeps its status and its model.",
            )
        ]

        Skill.objects.update(uploaded_by=None)
        assert _shared(admin_user).notices[0].body == "The current version is from Mar 4, 2026."

    def test_says_how_many_people_have_their_own_after_what_it_replaces(
        self, admin_user, member_user, other_user, skill_roots, upload
    ):
        upload("plan", owner=member_user)
        [one] = _shared(admin_user).notices
        assert (one.title, one.is_warning) == ("1 member has their own <code>plan</code>", False)

        upload("plan", owner=other_user)
        upload("other", owner=member_user)
        assert _shared(admin_user).button == "Upload"
        assert _shared(admin_user).notices == [
            UploadNotice(
                "2 members have their own <code>plan</code>",
                "Theirs stop loading, and their Skills page says why.",
                is_warning=False,
            )
        ]

        write_skill(skill_roots[0], "plan", "x")
        assert [notice.is_warning for notice in _shared(admin_user).notices] == [True, False]
        assert _shared(admin_user).button == "Replace for everyone"


class TestPersonalUpload:
    def test_a_free_name_changes_nothing_whoever_else_has_it(self, admin_user, member_user, skill_roots, upload):
        upload("plan", owner=member_user)

        effect = _personal(admin_user)

        assert (effect.current, effect.notices, effect.button) == (None, [], "Upload")

    @pytest.mark.parametrize(("root", "body"), [(0, BUILTIN_FIRST), (1, EVERYONE_FIRST), (None, EVERYONE_FIRST)])
    def test_a_shared_skill_of_the_name_keeps_it_from_loading(self, member_user, skill_roots, upload, root, body):
        if root is None:
            upload("plan")
        else:
            write_skill(skill_roots[root], "plan", "x")

        effect = _personal(member_user)

        assert (effect.notices, effect.button) == ([UploadNotice("Yours won’t load", body)], "Upload anyway")

    @pytest.mark.parametrize("is_taken", [False, True])
    def test_names_the_person_s_own_and_its_date(self, admin_user, member_user, skill_roots, upload, is_taken):
        upload("plan", owner=admin_user)
        mine = upload("plan", owner=member_user)
        Skill.objects.filter(pk=mine.pk).update(uploaded_at=_dated(2026, 3, 4))
        if is_taken:
            write_skill(skill_roots[0], "plan", "x")

        effect = _personal(member_user)

        assert (effect.current, effect.button) == (mine, "Replace plan")
        assert [notice.title for notice in effect.notices[:-1]] == ["Yours won’t load"] * is_taken
        assert effect.notices[-1] == UploadNotice(
            "You already have a skill named <code>plan</code>",
            "Uploading replaces the version from Mar 4, 2026. It keeps its status and its model.",
        )
