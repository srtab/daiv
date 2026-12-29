from __future__ import annotations

import uuid
from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import pytest
from skills.catalog import CatalogSkill, SkillOrigin
from skills.files import SkillFolder
from skills.listing import SkillList, SkillRow
from skills.models import SkillInvocation

from core.models import SiteConfiguration
from tests.unit_tests.conftest import write_skill


def _row(tmp_path, *, description: str = "", summary: str = "") -> SkillRow:
    skill = CatalogSkill("demo", SkillOrigin.BUILTIN, description, SkillFolder(tmp_path), summary=summary)
    return SkillRow(skill)


class TestText:
    def test_a_long_summary_is_cut_at_160_characters(self, tmp_path):
        text = _row(tmp_path, summary="x" * 200).text

        assert len(text) == 160
        assert text.endswith("…")

    def test_the_summary_comes_before_the_description(self, tmp_path):
        assert _row(tmp_path, summary="Deploys.", description="Use when deploying.").text == "Deploys."

    @pytest.mark.parametrize(
        ("description", "text"),
        [
            ("Deploys the app. Use when asked to.", "Deploys the app."),
            ("Deploys to a host, e.g. GitHub Pages. Use it.", "Deploys to a host, e.g. GitHub Pages."),
            ("Compares a branch vs. Main. Use it.", "Compares a branch vs. Main."),
            ("Reads config.py and more. Use it.", "Reads config.py and more."),
            ("Is it safe? Finds out.", "Is it safe?"),
            ("Folded\n  over lines. Then more.", "Folded over lines."),
            ("No full stop", "No full stop"),
            ("", ""),
        ],
    )
    def test_without_a_summary_it_is_the_description_s_first_sentence(self, tmp_path, description, text):
        assert _row(tmp_path, description=description).text == text


@pytest.mark.django_db
class TestSkillList:
    def _use(self, name: str, source: str, *, skill=None, days_ago: int = 0) -> None:
        use = SkillInvocation.objects.create(
            name=name, source=source, skill=skill, repo_slug="r", thread_id=uuid.uuid4()
        )
        SkillInvocation.objects.filter(pk=use.pk).update(created=timezone.now() - timedelta(days=days_ago))

    def test_uses_are_those_of_the_last_30_days_of_each_skill_of_a_name(self, admin_user, skill_roots, upload):
        for name in ("idle", "plan"):
            write_skill(skill_roots[0], name, "built-in")
        plan = upload("plan")
        for days_ago in (0, 29, 30):
            self._use("plan", "global", skill=plan, days_ago=days_ago)
        self._use("plan", "builtin")
        self._use("plan", "global")

        with CaptureQueriesContext(connection) as queries:
            rows = SkillList(admin_user).rows

        assert [(row.skill.name, row.uses) for row in rows] == [
            ("idle", "Not used in 30 days"),
            ("plan", "2 uses in 30 days"),
            ("plan", "1 use in 30 days"),
        ]
        assert sum("skills_skillinvocation" in query["sql"] for query in queries) == 1

    def test_a_member_s_rows_hold_nothing_only_admins_read(self, member_user, skill_roots, upload):
        write_skill(skill_roots[0], "plan", "built-in")
        upload("plan")
        self._use("plan", "global")

        for row in SkillList(member_user).rows:
            assert (row.uses, row.model, row.replaces, row.is_editable) == ("", "", "", False)

    @pytest.mark.parametrize(
        ("roots", "note"),
        [
            ((), ""),
            ((0,), "Replaces DAIV’s built-in <code>plan</code>."),
            ((1,), "Replaces the <code>plan</code> installed on the server."),
            ((0, 1), "Replaces the <code>plan</code> installed on the server."),
        ],
    )
    def test_an_upload_names_what_it_loads_in_place_of(self, admin_user, skill_roots, upload, roots, note):
        for root in roots:
            write_skill(skill_roots[root], "plan", "x")
        upload("plan")

        assert SkillList(admin_user).rows[0].replaces == note

    def test_a_mounted_skill_has_no_row_but_shadows_the_built_in_one(self, member_user, skill_roots):
        for root in skill_roots:
            write_skill(root, "init", "x")
        write_skill(skill_roots[1], "house-style", "x")

        skills = SkillList(member_user)

        assert [(row.skill.name, row.is_builtin) for row in skills.rows] == [("init", True)]
        assert skills.shadowed == 1

    def test_a_person_s_own_come_first_and_an_admin_sees_every_member_s_by_name(
        self, admin_user, member_user, skill_roots, upload
    ):
        write_skill(skill_roots[0], "init", "built-in")
        upload("zebra", owner=admin_user)
        upload("notes", owner=member_user)
        upload("notes", owner=admin_user)
        upload("alpha")

        def rows(user) -> list[tuple]:
            return [(row.skill.name, row.owner, row.is_own, row.is_editable) for row in SkillList(user).rows]

        assert rows(admin_user) == [
            ("notes", admin_user, True, True),
            ("zebra", admin_user, True, True),
            ("alpha", None, False, True),
            ("init", None, False, False),
            ("notes", member_user, False, False),
        ]
        assert rows(member_user) == [
            ("notes", member_user, True, True),
            ("alpha", None, False, False),
            ("init", None, False, False),
        ]

    def test_two_people_s_skills_of_one_name_count_their_own_uses(
        self, admin_user, member_user, other_user, skill_roots, upload
    ):
        for owner, uses in ((member_user, 2), (other_user, 3)):
            skill = upload("notes", owner=owner)
            for _ in range(uses):
                self._use("notes", "personal", skill=skill)

        with CaptureQueriesContext(connection) as queries:
            rows = SkillList(admin_user).rows

        assert {row.owner: row.uses for row in rows} == {
            member_user: "2 uses in 30 days",
            other_user: "3 uses in 30 days",
        }
        assert sum('FROM "accounts_user"' in query["sql"] for query in queries) == 1
        assert all(row.uses == "" for row in SkillList(member_user).rows)

    def test_a_model_entry_for_the_name_is_not_a_personal_skill_s(self, admin_user, skill_roots, upload):
        write_skill(skill_roots[0], "notes", "built-in")
        upload("notes", owner=admin_user)
        config = SiteConfiguration.objects.get_instance()
        config.agent_skill_models = {"notes": "openrouter:anthropic/claude-opus-5-5"}
        config.save()

        assert [bool(row.model) for row in SkillList(admin_user).rows] == [False, True]

    def test_says_when_the_person_has_none_and_when_they_have_the_most(self, member_user, skill_roots, fill_skills):
        assert (SkillList(member_user).has_own, SkillList(member_user).is_full) == (False, False)

        fill_skills(member_user)

        assert (SkillList(member_user).has_own, SkillList(member_user).is_full) == (True, True)
