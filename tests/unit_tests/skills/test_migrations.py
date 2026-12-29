from __future__ import annotations

import io
import logging
import uuid
import zipfile
from datetime import timedelta

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

import pytest
from skills.catalog import SkillCatalog, SkillOrigin
from skills.models import Skill, SkillInvocation
from skills.storage import SkillArchive

from tests.unit_tests.conftest import write_skill

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = "0004_plugin_skill_invocations"


def _migrate(name: str):
    return MigrationExecutor(connection).migrate([("skills", name)]).apps


def _to_head() -> None:
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


@pytest.fixture
def old_apps(monkeypatch, skill_roots):
    monkeypatch.setenv("DAIV_AGENT_CUSTOM_SKILLS_PATH", str(skill_roots[1]))
    try:
        yield _migrate(BEFORE)
    finally:
        _to_head()


def _old_upload(apps, name: str, uploader, **times):
    model = apps.get_model("skills", "GlobalSkill")
    row = model.objects.create(
        name=name, description=name, uploaded_by_id=uploader.pk, size_bytes=5, file_count=1, checksum="c"
    )
    model.objects.filter(pk=row.pk).update(**times)
    return row


def test_the_import_keeps_uploads_their_uploader_and_the_uses_since(
    old_apps, admin_user, skill_roots, build_skill_zip, caplog
):
    _, custom = skill_roots
    created, modified = timezone.now() - timedelta(days=9), timezone.now() - timedelta(days=3)
    for name in ("zipped", "unzipped", "lost"):
        _old_upload(old_apps, name, admin_user, created=created, modified=modified)
    content = build_skill_zip(skill_name="zipped")
    write_skill(custom, "zipped", "x")
    write_skill(custom, "unzipped", "x", {"scripts/run.py": "print()", "scripts/run.pyc": ""})
    (custom / "unzipped" / "SKILL.md").write_text(
        "---\nname: unzipped\ndescription: d\nmetadata:\n  summary: Runs it\n---\n"
    )
    (custom / ".zips").mkdir()
    (custom / ".zips" / "zipped.zip").write_bytes(content)
    write_skill(custom, "house-style", "mounted")
    uses = old_apps.get_model("skills", "SkillInvocation").objects
    for source, when in (("global", 1), ("global", 20), ("builtin", 1)):
        use = uses.create(name="zipped", source=source, repo_slug="r", thread_id=uuid.uuid4())
        uses.filter(pk=use.pk).update(created=timezone.now() - timedelta(days=when))

    with caplog.at_level(logging.ERROR, logger="daiv.skills"):
        _to_head()

    zipped, unzipped, lost = (Skill.objects.get(name=name) for name in ("zipped", "unzipped", "lost"))
    assert {skill.uploaded_by for skill in (zipped, unzipped, lost)} == {admin_user}
    assert {skill.uploaded_at for skill in (zipped, unzipped, lost)} == {modified}
    assert zipped.modified == modified
    assert SkillArchive.load(zipped.archive_digest).content == content
    assert (zipped.size_bytes, zipped.summary, unzipped.summary) == (len(content), "", "Runs it")
    assert set(SkillArchive.load(unzipped.archive_digest).files()) == {"SKILL.md", "scripts/run.py"}
    assert (custom / ".zips" / "unzipped.zip").is_file()
    assert lost.archive_digest == ""
    (record,) = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert "'lost'" in record.getMessage()
    assert SkillInvocation.objects.get(skill=zipped).created > created
    assert SkillInvocation.objects.filter(skill=None).count() == 2
    assert {name: skill.origin for name, skill in SkillCatalog.for_user(None).loading.items()} == {
        "zipped": SkillOrigin.UPLOADED,
        "unzipped": SkillOrigin.UPLOADED,
        "house-style": SkillOrigin.MOUNTED,
    }


def test_a_damaged_zip_is_made_again_from_the_folder(old_apps, admin_user, skill_roots):
    _, custom = skill_roots
    _old_upload(old_apps, "demo", admin_user)
    write_skill(custom, "demo", "from the folder")
    (custom / ".zips").mkdir()
    (custom / ".zips" / "demo.zip").write_bytes(b"cut short")

    _to_head()

    files = SkillArchive.load(Skill.objects.get(name="demo").archive_digest).files()
    assert b"from the folder" in files["SKILL.md"]
    assert zipfile.is_zipfile(io.BytesIO((custom / ".zips" / "demo.zip").read_bytes()))


def test_going_back_deletes_personal_skills_and_leaves_the_old_files(
    old_apps, admin_user, member_user, skill_roots, build_skill_zip
):
    _, custom = skill_roots
    row = _old_upload(old_apps, "demo", admin_user)
    write_skill(custom, "demo", "x")
    (custom / ".zips").mkdir()
    (custom / ".zips" / "demo.zip").write_bytes(build_skill_zip())
    _to_head()
    Skill.objects.create(name="demo", scope="user", user=member_user, size_bytes=1, file_count=1)

    apps = _migrate(BEFORE)

    (kept,) = apps.get_model("skills", "GlobalSkill").objects.all()
    assert (kept.pk, kept.name, kept.uploaded_by_id) == (row.pk, "demo", admin_user.pk)
    assert (custom / "demo" / "SKILL.md").is_file()
    assert (custom / ".zips" / "demo.zip").is_file()
