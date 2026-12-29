from __future__ import annotations

import pytest
from skills.catalog import SkillCatalog, SkillOrigin
from skills.controls import SkillDialogs, SkillSwitch
from skills.models import Skill

from core.models import LoadStatus
from tests.unit_tests.conftest import write_skill

pytestmark = pytest.mark.django_db

WONT_LOAD = (
    "Runs that start from now on won’t load it, and DAIV answers /<code>demo</code> by saying it’s disabled. "
    "You can turn it on again here."
)
DOWNLOAD_FIRST = "Runs that start from now on won’t load it. Download it first if you may need it."


def _switch(viewer, origin: SkillOrigin) -> SkillSwitch | None:
    catalog = SkillCatalog.for_page(viewer)
    [skill] = [skill for skill in catalog.entries if skill.origin == origin]
    return SkillSwitch.of(skill, catalog, viewer)


def _dialogs(viewer, origin: SkillOrigin = SkillOrigin.UPLOADED) -> SkillDialogs:
    catalog = SkillCatalog.for_page(viewer)
    [skill] = [skill for skill in catalog.entries if skill.origin == origin]
    return SkillDialogs(skill, catalog)


class TestDialogs:
    @pytest.mark.parametrize(
        ("roots", "title", "body", "loads_again"),
        [
            ((), "Disable <code>demo</code> for everyone?", WONT_LOAD, ""),
            (
                (0,),
                "Disable this <code>demo</code> for everyone?",
                "Runs that start from now on load DAIV’s built-in <code>demo</code> instead.",
                " DAIV’s built-in <code>demo</code> loads again.",
            ),
            (
                (0, 1),
                "Disable this <code>demo</code> for everyone?",
                "Runs that start from now on load the <code>demo</code> installed on the server instead.",
                " The <code>demo</code> installed on the server loads again.",
            ),
        ],
    )
    def test_of_an_upload_say_what_loads_instead(
        self, admin_user, skill_roots, upload, roots, title, body, loads_again
    ):
        for root in roots:
            write_skill(skill_roots[root], "demo", "x")
        upload("demo")

        dialogs = _dialogs(admin_user)

        assert (dialogs.disable_title, dialogs.disable_body) == (title, body)
        assert dialogs.delete_title == "Delete <code>demo</code> for everyone?"
        assert dialogs.delete_body == DOWNLOAD_FIRST + loads_again

    def test_of_one_that_does_not_load_promise_no_return(self, admin_user, skill_roots, upload):
        write_skill(skill_roots[0], "demo", "x")
        upload("demo")
        Skill.objects.update(status=LoadStatus.DISABLED)

        assert _dialogs(admin_user).delete_body == DOWNLOAD_FIRST

    def test_of_a_personal_skill_name_nobody_else(self, member_user, skill_roots, upload):
        upload("demo", owner=member_user)

        dialogs = _dialogs(member_user, SkillOrigin.PERSONAL)

        assert (dialogs.delete_title, dialogs.delete_body) == ("Delete <code>demo</code>?", DOWNLOAD_FIRST)


class TestSwitch:
    def test_only_whoever_may_change_the_skill_has_one(self, admin_user, member_user, skill_roots, upload):
        write_skill(skill_roots[0], "init", "x")
        upload("demo")
        upload("notes", owner=member_user)

        def switched(viewer) -> list[bool]:
            return [
                _switch(viewer, origin) is not None
                for origin in (SkillOrigin.BUILTIN, SkillOrigin.UPLOADED, SkillOrigin.PERSONAL)
            ]

        assert switched(admin_user) == [True, True, False]
        assert switched(member_user) == [False, False, True]

    def test_the_built_in_plan_has_none_and_an_upload_of_its_name_has(self, admin_user, skill_roots, upload):
        write_skill(skill_roots[0], "plan", "x")
        upload("plan")

        assert _switch(admin_user, SkillOrigin.BUILTIN) is None
        assert _switch(admin_user, SkillOrigin.UPLOADED) is not None

    def test_asks_only_when_everyone_loses_a_skill_that_loads(
        self, admin_user, member_user, skill_roots, upload, lose_files
    ):
        write_skill(skill_roots[0], "demo", "x")
        assert _switch(admin_user, SkillOrigin.BUILTIN).asks

        skill = upload("demo")
        assert _switch(admin_user, SkillOrigin.UPLOADED).asks
        assert not _switch(admin_user, SkillOrigin.BUILTIN).asks

        lose_files(skill)
        assert not _switch(admin_user, SkillOrigin.UPLOADED).asks

        upload("notes", owner=member_user)
        assert not _switch(member_user, SkillOrigin.PERSONAL).asks

    def test_asks_for_the_other_status(self, admin_user, skill_roots, upload):
        upload("demo")
        on = _switch(admin_user, SkillOrigin.UPLOADED)
        Skill.objects.update(status=LoadStatus.DISABLED)
        off = _switch(admin_user, SkillOrigin.UPLOADED)

        assert (on.is_on, on.wanted) == (True, LoadStatus.DISABLED)
        assert (off.is_on, off.wanted, off.asks) == (False, LoadStatus.ACTIVE, False)
