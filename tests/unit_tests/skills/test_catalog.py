from __future__ import annotations

import logging

from django.core.files.base import ContentFile

import pytest
from skills.catalog import FolderSkills, SkillCatalog, SkillOrigin
from skills.constants import BUILTIN_SKILLS_PATH, PLAN_SKILL
from skills.models import DisabledBuiltinSkill, Skill
from skills.storage import SkillArchive

from core.model_choice import EMPTY_CHOICE, ModelChoice
from core.models import LoadStatus
from tests.unit_tests.conftest import write_skill

pytestmark = pytest.mark.django_db


def _loading(catalog: SkillCatalog) -> dict[str, tuple[SkillOrigin, str]]:
    return {name: (skill.origin, skill.description) for name, skill in catalog.loading.items()}


def test_an_uploaded_skill_comes_before_a_mounted_one_and_that_before_the_builtin(skill_roots, upload):
    builtin, custom = skill_roots
    for name in ("all", "two", "one"):
        write_skill(builtin, name, "built-in")
    for name in ("all", "two"):
        write_skill(custom, name, "mounted")
    upload("all", description="uploaded")

    catalog = SkillCatalog.for_user(None)

    assert _loading(catalog) == {
        "all": (SkillOrigin.UPLOADED, "uploaded"),
        "one": (SkillOrigin.BUILTIN, "built-in"),
        "two": (SkillOrigin.MOUNTED, "mounted"),
    }
    assert [(skill.origin, skill.taken_by) for skill in catalog.entries if skill.name == "all"] == [
        (SkillOrigin.UPLOADED, None),
        (SkillOrigin.MOUNTED, SkillOrigin.UPLOADED),
        (SkillOrigin.BUILTIN, SkillOrigin.UPLOADED),
    ]


def test_an_upload_without_its_files_makes_way_for_the_next_and_is_lost(skill_roots, upload, lose_files):
    builtin, _ = skill_roots
    write_skill(builtin, "security-audit", "built-in")
    skill = upload("security-audit", description="uploaded")
    lose_files(skill)

    catalog = SkillCatalog.for_user(None)

    assert _loading(catalog) == {"security-audit": (SkillOrigin.BUILTIN, "built-in")}
    assert [lost.name for lost in catalog.lost] == ["security-audit"]


def test_a_damaged_upload_keeps_its_name_from_the_builtin(skill_roots, upload, media):
    builtin, _ = skill_roots
    write_skill(builtin, "plan", "built-in")
    key = SkillArchive.key(upload("plan").archive_digest)
    media.delete(key)
    media.save(key, ContentFile(b"damaged"))

    catalog = SkillCatalog.for_user(None)

    assert catalog.loading["plan"].origin == SkillOrigin.UPLOADED
    assert catalog.lost == ()


def test_a_disabled_skill_is_named_only_when_nothing_takes_its_name(skill_roots, upload):
    builtin, _ = skill_roots
    write_skill(builtin, "plan", "built-in")
    upload("plan")
    upload("deploy")
    Skill.objects.update(status=LoadStatus.DISABLED)

    catalog = SkillCatalog.for_user(None)

    assert _loading(catalog) == {"plan": (SkillOrigin.BUILTIN, "built-in")}
    assert catalog.disabled("plan") is None
    assert catalog.disabled("deploy").name == "deploy"


def test_a_personal_skill_loads_only_in_the_runs_of_its_owner(skill_roots, admin_user, member_user, upload):
    mine = upload("release-notes", owner=member_user, description="the member's")
    theirs = upload("release-notes", owner=admin_user, description="the admin's")

    assert SkillCatalog.for_user(None).entries == ()
    assert _loading(SkillCatalog.for_user(member_user.pk)) == {"release-notes": (SkillOrigin.PERSONAL, "the member's")}
    [skill] = SkillCatalog.for_user(member_user.pk).entries
    assert (skill.skill_id, skill.owner_id, skill.address) == (mine.pk, member_user.pk, {"pk": mine.pk})
    assert _loading(SkillCatalog.for_user(admin_user.pk)) == {"release-notes": (SkillOrigin.PERSONAL, "the admin's")}
    assert {skill.skill_id for skill in SkillCatalog.for_page(member_user).entries} == {mine.pk}
    page = SkillCatalog.for_page(admin_user)
    assert {skill.skill_id for skill in page.entries} == {mine.pk, theirs.pk}
    assert all(skill.taken_by is None for skill in page.entries)
    assert page.loading["release-notes"].skill_id == theirs.pk


@pytest.mark.parametrize(
    ("shared", "taken_by", "loads"),
    [
        ("builtin", SkillOrigin.BUILTIN, SkillOrigin.BUILTIN),
        ("mounted", SkillOrigin.MOUNTED, SkillOrigin.MOUNTED),
        ("uploaded", SkillOrigin.UPLOADED, SkillOrigin.UPLOADED),
        ("disabled", SkillOrigin.UPLOADED, None),
        ("lost", SkillOrigin.UPLOADED, None),
        ("lost over a built-in", SkillOrigin.BUILTIN, SkillOrigin.BUILTIN),
    ],
)
def test_any_shared_skill_of_the_name_keeps_a_personal_one_from_loading(
    skill_roots, member_user, upload, lose_files, shared, taken_by, loads
):
    upload("plan", owner=member_user, description="mine")
    if shared in ("builtin", "lost over a built-in"):
        write_skill(skill_roots[0], "plan", "x")
    elif shared == "mounted":
        write_skill(skill_roots[1], "plan", "x")
    if shared not in ("builtin", "mounted"):
        row = upload("plan")
        if shared == "disabled":
            Skill.objects.filter(pk=row.pk).update(status=LoadStatus.DISABLED)
        elif shared != "uploaded":
            lose_files(row)

    catalog = SkillCatalog.for_user(member_user.pk)

    [mine] = [skill for skill in catalog.entries if skill.origin == SkillOrigin.PERSONAL]
    assert (mine.taken_by, mine.loads) == (taken_by, False)
    assert catalog.holder("plan").origin == taken_by
    loading = catalog.loading.get("plan")
    assert (loading and loading.origin) == loads


def test_what_is_lost_or_disabled_of_someone_else_is_no_matter_of_the_person_s(
    skill_roots, admin_user, member_user, upload, lose_files
):
    lose_files(upload("notes", owner=member_user, description="lost"))
    off = upload("report", owner=member_user)
    Skill.objects.filter(pk=off.pk).update(status=LoadStatus.DISABLED)

    own, page = SkillCatalog.for_user(member_user.pk), SkillCatalog.for_page(admin_user)

    assert [skill.name for skill in own.lost] == ["notes"]
    assert own.disabled("report").skill_id == off.pk
    assert page.lost == ()
    assert page.disabled("report") is None
    assert page.loading == {}


def test_a_lost_personal_skill_whose_name_is_taken_is_not_missed(skill_roots, member_user, upload, lose_files):
    write_skill(skill_roots[0], "plan", "built-in")
    lose_files(upload("plan", owner=member_user))

    assert SkillCatalog.for_user(member_user.pk).lost == ()


def test_a_personal_skill_never_counts_as_what_an_upload_replaces(skill_roots, admin_user, upload):
    upload("plan", owner=admin_user)

    assert SkillCatalog.for_page(admin_user).without_upload("plan") is None


def test_a_repositorys_skill_is_not_the_runs_one_of_its_name(skill_roots, member_user, upload):
    upload("notes", owner=member_user)
    catalog = SkillCatalog.for_user(member_user.pk)

    assert catalog.placed("notes", "/workspace/skills/notes/SKILL.md").origin == SkillOrigin.PERSONAL
    assert catalog.placed("notes", "/workspace/repo/.agents/skills/notes/SKILL.md") is None


def test_an_old_uploads_folder_never_loads_as_mounted(skill_roots):
    _, custom = skill_roots
    write_skill(custom, "old", "left behind")
    write_skill(custom, "house-style", "mounted")
    (custom / ".zips").mkdir()
    (custom / ".zips" / "old.zip").write_bytes(b"zip")

    assert _loading(SkillCatalog.for_user(None)) == {"house-style": (SkillOrigin.MOUNTED, "mounted")}


def test_hidden_folders_and_bytecode_are_no_skills(skill_roots):
    builtin, custom = skill_roots
    (builtin / "__pycache__").mkdir()
    write_skill(custom / ".trash", "demo.123", "trashed copy")

    catalog = SkillCatalog.for_user(None)

    assert (catalog.entries, catalog.warnings) == ((), ())


@pytest.mark.parametrize("custom", [None, "missing"])
def test_the_builtins_load_without_a_mounted_folder(skill_roots, monkeypatch, caplog, custom):
    builtin, _ = skill_roots
    write_skill(builtin, "plan", "built-in")
    monkeypatch.setattr("skills.conf.settings.CUSTOM_SKILLS_PATH", custom and builtin.parent / custom)

    with caplog.at_level(logging.DEBUG, logger="daiv.skills"):
        assert set(SkillCatalog.for_user(None).loading) == {"plan"}
    assert caplog.records == []


def test_an_unreadable_mounted_folder_is_warned_about_without_its_path(skill_roots, caplog, chmod):
    builtin, custom = skill_roots
    write_skill(builtin, "plan", "x")
    write_skill(custom, "deploy", "x")
    chmod(custom, 0)

    catalog = SkillCatalog.for_user(None)

    assert set(catalog.loading) == {"plan"}
    assert catalog.warnings == ("Some global skills failed to load: Permission denied",)
    assert str(custom) in caplog.text


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        pytest.param(b"no frontmatter\n", "its SKILL.md has no valid name and description", id="no-frontmatter"),
        pytest.param(b"---\nname: [un\n---\n", "its SKILL.md has no valid name and description", id="malformed-yaml"),
        pytest.param(
            b"---\nname: broken\ndescription: d\nreleased: 2026-13-01\n---\n",
            "its SKILL.md has no valid name and description",
            id="impossible-date",
        ),
        pytest.param(b"---\nname: broken\n---\n", "its SKILL.md has no valid name and description", id="undescribed"),
        pytest.param(b"\xff\xfe---\n", "its SKILL.md is not UTF-8 text", id="not-utf8"),
        pytest.param(b"---\nname: ../x\ndescription: d\n---\n", "its name can't be a folder's name", id="unsafe-name"),
        pytest.param(None, "no readable SKILL.md", id="no-skill-md"),
    ],
)
def test_a_broken_mounted_skill_is_left_out_and_makes_way_for_the_builtin(skill_roots, content, reason):
    builtin, custom = skill_roots
    write_skill(builtin, "broken", "built-in")
    (custom / "broken").mkdir()
    if content is not None:
        (custom / "broken" / "SKILL.md").write_bytes(content)

    catalog = SkillCatalog.for_user(None)

    assert _loading(catalog) == {"broken": (SkillOrigin.BUILTIN, "built-in")}
    assert catalog.warnings == (f"Cannot load skill 'broken': {reason}",)


def test_a_mounted_skill_has_the_name_its_skill_md_gives(skill_roots):
    _, custom = skill_roots
    (custom / "team-review").mkdir()
    (custom / "team-review" / "SKILL.md").write_text("---\nname: review-team\ndescription: Review\n---\n")

    assert set(SkillCatalog.for_user(None).loading) == {"review-team"}


def test_the_declared_model_is_the_one_of_the_skill_that_loads(skill_roots, upload, media):
    builtin, custom = skill_roots
    for root, level in ((builtin, "low"), (custom, "high")):
        (root / "code-review").mkdir()
        (root / "code-review" / "SKILL.md").write_text(
            f"---\nname: code-review\ndescription: d\nmetadata:\n  thinking_level: {level}\n---\n"
        )

    assert SkillCatalog.for_user(None).loading["code-review"].declared_choice == ModelChoice(thinking_level="high")

    uploaded = upload("code-review", metadata={"thinking_level": "xhigh"})
    assert SkillCatalog.for_user(None).loading["code-review"].declared_choice == ModelChoice(thinking_level="xhigh")

    key = SkillArchive.key(uploaded.archive_digest)
    media.delete(key)
    media.save(key, ContentFile(b"damaged"))
    assert SkillCatalog.for_user(None).loading["code-review"].declared_choice == EMPTY_CHOICE


def test_a_page_s_address_is_an_upload_s_row_or_a_built_in_name_and_a_mounted_skill_has_none(skill_roots, upload):
    for root in skill_roots:
        write_skill(root, "plan", "x")
    skill = upload("plan")

    assert [entry.address for entry in SkillCatalog.for_user(None).with_page] == [{"pk": skill.pk}, {"name": "plan"}]


def test_every_built_in_skill_has_a_summary_that_fits_its_row():
    skills = FolderSkills(BUILTIN_SKILLS_PATH, SkillOrigin.BUILTIN).skills

    assert len(skills) >= 5
    assert {skill.name: len(skill.summary) for skill in skills if not 1 <= len(skill.summary) <= 160} == {}


def test_a_page_of_one_name_reads_no_stored_skill_of_another(skill_roots, admin_user, member_user, upload):
    write_skill(skill_roots[0], "plan", "built-in")
    mine = upload("plan", owner=member_user)
    upload("notes", owner=member_user)

    page = SkillCatalog.for_page(admin_user, name="plan")

    assert [skill.skill_id for skill in page.entries] == [None, mine.pk]
    assert page.entries == tuple(skill for skill in SkillCatalog.for_page(admin_user).entries if skill.name == "plan")


def test_a_disabled_built_in_skill_loads_for_nobody_and_a_new_one_starts_active(skill_roots, member_user, upload):
    for name in ("audit", "new"):
        write_skill(skill_roots[0], name, "built-in")
    DisabledBuiltinSkill.objects.create(name="audit")
    upload("audit", owner=member_user)

    catalog = SkillCatalog.for_user(member_user.pk)

    assert _loading(catalog) == {"new": (SkillOrigin.BUILTIN, "built-in")}
    assert catalog.disabled("audit").origin == SkillOrigin.BUILTIN
    assert [skill.taken_by for skill in catalog.entries if skill.is_personal] == [SkillOrigin.BUILTIN]


def test_the_status_of_a_built_in_skill_is_no_other_origin_s(skill_roots, upload):
    for root in skill_roots:
        write_skill(root, "audit", "folder")
    DisabledBuiltinSkill.objects.create(name="audit")

    assert _loading(SkillCatalog.for_user(None))["audit"][0] == SkillOrigin.MOUNTED
    upload("audit")
    assert _loading(SkillCatalog.for_user(None))["audit"][0] == SkillOrigin.UPLOADED


def test_a_disabled_upload_makes_way_and_then_nothing_loads(skill_roots, upload):
    write_skill(skill_roots[0], "init", "built-in")
    upload("init")
    Skill.objects.update(status=LoadStatus.DISABLED)
    assert _loading(SkillCatalog.for_user(None)) == {"init": (SkillOrigin.BUILTIN, "built-in")}

    DisabledBuiltinSkill.objects.create(name="init")

    catalog = SkillCatalog.for_user(None)
    assert _loading(catalog) == {}
    assert catalog.disabled("init").origin == SkillOrigin.UPLOADED


def test_only_a_shared_code_review_reviews(skill_roots, member_user, upload):
    upload("code-review", owner=member_user)
    assert "code-review" in SkillCatalog.for_user(member_user.pk).loading
    assert not SkillCatalog.for_user(member_user.pk).loads_review

    write_skill(skill_roots[0], "code-review", "built-in")
    assert SkillCatalog.for_user(member_user.pk).loads_review

    DisabledBuiltinSkill.objects.create(name="code-review")
    assert not SkillCatalog.for_user(member_user.pk).loads_review


def test_the_plan_skill_daiv_ships_is_always_on():
    [plan] = [skill for skill in SkillCatalog.for_user(None).entries if skill.name == PLAN_SKILL]

    assert plan.is_always_on
    assert plan.loads
