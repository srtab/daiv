from __future__ import annotations

import logging

from django.core.files.base import ContentFile

import pytest
from skills.catalog import FolderSkills, SkillCatalog, SkillOrigin
from skills.constants import BUILTIN_SKILLS_PATH
from skills.models import Skill, SkillScope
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


def test_a_personal_row_is_in_nobodys_catalog(skill_roots, member_user, upload):
    own = upload("private")
    Skill.objects.filter(pk=own.pk).update(scope=SkillScope.USER, user=member_user)

    for catalog in (
        SkillCatalog.for_user(None),
        SkillCatalog.for_user(member_user.pk),
        SkillCatalog.for_page(member_user),
    ):
        assert catalog.entries == ()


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
