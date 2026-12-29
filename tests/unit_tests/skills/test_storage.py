from __future__ import annotations

import io
import logging
import struct
import tracemalloc
import zipfile
from unittest.mock import patch

from django.core.files.base import ContentFile

import pytest
from skills.files import SkillFilesError
from skills.storage import OldUpload, SkillArchive, StoredSkill

from tests.unit_tests.conftest import write_skill


def test_its_files_are_relative_to_the_skills_folder_without_noise(build_skill_zip):
    content = build_skill_zip(
        extra_files={"scripts/run.py": b"print()", "scripts/__pycache__/run.pyc": b"x", ".gitignore": b"x"}
    )

    assert set(SkillArchive(content).files()) == {"SKILL.md", "scripts/run.py"}


def test_its_sizes_and_one_file_are_those_of_its_files(build_skill_zip):
    archive = SkillArchive(build_skill_zip(extra_files={"scripts/run.py": b"print()", ".gitignore": b"x"}))

    assert archive.sizes() == {path: len(content) for path, content in archive.files().items()}
    assert archive.file("scripts/run.py") == b"print()"
    for path in (".gitignore", "demo/scripts/run.py", "../demo/SKILL.md"):
        with pytest.raises(KeyError):
            archive.file(path)


def test_a_file_larger_than_it_declares_is_not_unpacked_whole(build_skill_zip):
    size = 50 * 1024 * 1024
    content = build_skill_zip(extra_files={"big.md": bytes(size)}).replace(
        struct.pack("<I", size), struct.pack("<I", 10)
    )

    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        tracemalloc.start()
        try:
            with pytest.raises(zipfile.BadZipFile):
                SkillArchive.read_member(archive, archive.getinfo("demo/big.md"))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

    assert peak < size / 10


@pytest.mark.django_db
def test_only_a_file_that_is_not_there_is_missing(build_skill_zip, media, caplog):
    archive = SkillArchive(build_skill_zip())
    assert SkillArchive.is_missing(archive.digest)
    assert SkillArchive.is_missing("")

    archive.store()
    assert not SkillArchive.is_missing(archive.digest)

    with (
        caplog.at_level(logging.ERROR, logger="daiv.skills"),
        patch.object(media, "size", side_effect=PermissionError("denied")),
    ):
        assert not SkillArchive.is_missing(archive.digest)
    assert "Could not look up the skill archive" in caplog.text


@pytest.mark.parametrize("content", [b"not a zip", None], ids=["damaged", "gone"])
def test_an_upload_whose_zip_cannot_be_read_says_so_without_a_path(media, build_skill_zip, content):
    digest = SkillArchive(build_skill_zip()).digest
    if content is not None:
        media.save(SkillArchive.key(digest), ContentFile(content))

    skill = StoredSkill(digest)
    for read in (skill.read, skill.read_skill_md, skill.sizes, lambda: skill.read_file("SKILL.md")):
        with pytest.raises(SkillFilesError, match=r"^its files could not be read$"):
            read()


def test_an_old_folder_that_cannot_be_removed_keeps_the_zip_that_marks_it(skill_roots, caplog):
    _, custom = skill_roots
    write_skill(custom, "old", "x")
    (custom / ".zips").mkdir()
    (custom / ".zips" / "old.zip").write_bytes(b"zip")

    with patch("skills.storage.shutil.rmtree", side_effect=PermissionError("denied")):
        OldUpload("old").remove()

    assert OldUpload("old").exists()
    assert "Could not remove the old upload" in caplog.text


def test_a_folder_the_operator_mounted_is_never_removed(skill_roots):
    _, custom = skill_roots
    write_skill(custom, "mounted", "x")

    OldUpload("mounted").remove()

    assert (custom / "mounted" / "SKILL.md").exists()
