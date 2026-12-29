from __future__ import annotations

import io
import json
import logging
import tarfile

from django.core.files.base import ContentFile

import pytest
from skills.bundle import SkillBundle, SkillText
from skills.catalog import SkillCatalog
from skills.storage import SkillArchive

from tests.unit_tests.conftest import folder_catalog, write_skill


def _members(parts) -> dict[str, tarfile.TarInfo]:
    members = {}
    for part in parts:
        with tarfile.open(fileobj=io.BytesIO(part), mode="r:gz") as tar:
            members |= {member.name: member for member in tar.getmembers()}
    return members


def test_packs_each_skill_under_its_name_as_regular_files(tmp_path):
    long_name = f"{'n' * 120}.md"
    write_skill(tmp_path, "plan", "x", {"scripts/run.py": "print()", long_name: "x"})
    (tmp_path / "plan" / "scripts" / "run.py").chmod(0o755)

    members = _members(SkillBundle(folder_catalog(tmp_path)).parts())

    assert set(members) == {"plan/SKILL.md", "plan/scripts/run.py", f"plan/{long_name}"}
    assert all(member.isreg() for member in members.values())
    assert (members["plan/SKILL.md"].mode, members["plan/scripts/run.py"].mode) == (0o644, 0o755)


def test_splits_into_parts_and_starts_over_when_asked_again(tmp_path, monkeypatch):
    monkeypatch.setattr(SkillBundle, "MAX_PART_BYTES", 5000)
    write_skill(tmp_path, "plan", "x", {f"{i}.md": "x" * 500 for i in range(5)})
    (tmp_path / "broken").mkdir()
    bundle = SkillBundle(folder_catalog(tmp_path))
    next(bundle.parts())

    parts = list(bundle.parts())

    assert len(parts) > 1
    assert all(len(part) <= 5000 for part in parts)
    assert set(_members(parts)) == {"plan/SKILL.md", *(f"plan/{i}.md" for i in range(5))}
    assert bundle.warnings == ["Cannot load skill 'broken': no readable SKILL.md"]


def test_a_file_no_part_can_hold_is_left_out_and_named(tmp_path, monkeypatch):
    monkeypatch.setattr(SkillBundle, "MAX_PART_BYTES", 5000)
    write_skill(tmp_path, "plan", "x", {"big.md": "x" * 6000})
    bundle = SkillBundle(folder_catalog(tmp_path))

    assert set(_members(bundle.parts())) == {"plan/SKILL.md"}
    assert bundle.warnings == ["Skill 'plan' may be incomplete: 'big.md' is too large"]


@pytest.mark.django_db
@pytest.mark.parametrize("failure", ["damaged", "gone-since", "unreadable"])
def test_an_upload_that_cannot_be_read_is_left_out_logged_and_not_replaced_by_the_builtin(
    skill_roots, upload, media, monkeypatch, caplog, failure
):
    builtin, _ = skill_roots
    write_skill(builtin, "plan", "built-in")
    key = SkillArchive.key(upload("plan").archive_digest)
    if failure == "unreadable":
        monkeypatch.setattr(type(media._wrapped), "size", _refuse)
        monkeypatch.setattr(type(media._wrapped), "open", _refuse)
    catalog = SkillCatalog.for_user(None)
    if failure != "unreadable":
        media.delete(key)
    if failure == "damaged":
        media.save(key, ContentFile(b"damaged"))
    bundle = SkillBundle(catalog)

    with caplog.at_level(logging.ERROR, logger="daiv.skills"):
        assert list(bundle.parts()) == []

    assert bundle.warnings == ["Cannot load skill 'plan': its files could not be read"]
    assert "Skill 'plan' is left out of the run" in caplog.text


def _refuse(*args, **kwargs):
    raise PermissionError("denied")


def test_an_empty_catalog_has_no_part_and_leaves_an_empty_folder(tmp_path):
    bundle = SkillBundle()
    bundle.extract(tmp_path / "skills")

    assert list(bundle.parts()) == []
    assert list((tmp_path / "skills").iterdir()) == []


class TestSkillText:
    LINE = "A line of this skill that is well over forty characters long."

    @pytest.fixture
    def text(self) -> SkillText:
        text = SkillText()
        text.add(f"# Title\n\n    {self.LINE}\nshort line\n".encode())
        text.add(b"\xff\xfe binary")
        return text

    @pytest.mark.parametrize("result", [LINE, f"  12\t{LINE}", f"SKILL.md:3:{LINE[:45]}", f"x{LINE}y"])
    def test_a_long_line_is_found_wherever_it_starts(self, text, result):
        assert text.appears_in(result)

    @pytest.mark.parametrize("result", ["", "# Title\nshort line", LINE[:39], LINE[5:]])
    def test_short_lines_and_other_text_are_not(self, text, result):
        assert not text.appears_in(result)

    @pytest.mark.parametrize(
        "line", ["Não publique a versão antes de avisar a equipa.", 'Say "the tide is out" before "the tide is in".']
    )
    def test_a_line_is_found_in_a_result_that_is_json(self, line):
        text = SkillText()
        text.add(line.encode())
        assert text.appears_in(json.dumps({"commands": [{"output": f"first\n{line}\n"}]}))

    @pytest.mark.parametrize("rule", ["-" * 60, "=" * 60, "|---" * 15])
    def test_a_rule_is_no_skill_text(self, rule):
        text = SkillText()
        text.add(rule.encode())
        assert not text.appears_in(rule)
