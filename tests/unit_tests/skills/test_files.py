from __future__ import annotations

import logging

import pytest
from skills.files import SkillContent, SkillDocument, SkillFile, SkillFilesError, SkillFolder

from core.model_choice import EMPTY_CHOICE, ModelChoice
from tests.unit_tests.conftest import write_skill


def test_a_folder_leaves_out_bytecode_and_keeps_the_executable_bit(tmp_path):
    write_skill(
        tmp_path, "plan", "x", {"scripts/run.py": "print()", "scripts/run.pyc": "", "scripts/__pycache__/run.pyc": ""}
    )
    (tmp_path / "plan" / "scripts" / "run.py").chmod(0o755)

    files, left_out = SkillFolder(tmp_path / "plan").read()

    assert set(files) == {"SKILL.md", "scripts/run.py"}
    assert files["scripts/run.py"] == SkillFile(b"print()", executable=True)
    assert (files["SKILL.md"].executable, left_out) == (False, ())


def test_a_linked_file_is_read_as_the_file_it_points_to(tmp_path):
    write_skill(tmp_path, "plan", "x")
    (tmp_path / "shared.md").write_text("shared")
    (tmp_path / "plan" / "shared.md").symlink_to(tmp_path / "shared.md")

    assert SkillFolder(tmp_path / "plan").read().files["shared.md"].content == b"shared"


@pytest.mark.parametrize(
    ("unreadable", "expected"),
    [
        pytest.param("scripts", "failed to read a directory (Permission denied)", id="directory"),
        pytest.param("scripts/run.py", "failed to load 'run.py' (Permission denied)", id="file"),
    ],
)
def test_an_unreadable_asset_is_named_and_the_host_path_only_logged(tmp_path, chmod, caplog, unreadable, expected):
    write_skill(tmp_path, "plan", "x", {"scripts/run.py": "print()"})
    chmod(tmp_path / "plan" / unreadable, 0)

    with caplog.at_level(logging.WARNING, logger="daiv.skills"):
        content = SkillFolder(tmp_path / "plan").read()

    assert (set(content.files), content.left_out) == ({"SKILL.md"}, (expected,))
    assert str(tmp_path / "plan" / unreadable) in caplog.text


@pytest.mark.parametrize("unreadable", [".", "SKILL.md"])
def test_a_folder_whose_skill_md_cannot_be_read_is_no_skill(tmp_path, chmod, unreadable):
    write_skill(tmp_path, "plan", "x")
    chmod(tmp_path / "plan" / unreadable, 0)

    with pytest.raises(SkillFilesError) as raised:
        SkillFolder(tmp_path / "plan").read()

    assert str(tmp_path) not in str(raised.value)


def test_content_has_nothing_left_out_by_default():
    assert SkillContent({}).left_out == ()


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ("  model: a:b\n  thinking_level: High\n", ModelChoice("a:b", "high")),
        ("  thinking_level: off\n", ModelChoice(thinking_level="off")),
        ("  summary: Plans\n", EMPTY_CHOICE),
    ],
    ids=["both", "unquoted-off", "neither"],
)
def test_the_declared_model_and_level_are_read_from_the_metadata(metadata, expected):
    text = f"---\nname: demo\ndescription: d\nmetadata:\n{metadata}---\n\nBody\n"

    assert SkillDocument(text, name="demo").declared_choice == expected


def test_the_summary_is_the_metadatas_and_the_body_follows_the_frontmatter():
    document = SkillDocument("---\nname: demo\ndescription: d\nmetadata:\n  summary: Plans\n---\n\nBody\n", name="demo")

    assert (document.summary, document.body) == ("Plans", "Body\n")
    assert SkillDocument("---\nname: demo\ndescription: d\n---\n\nBody\n", name="demo").summary == ""


@pytest.mark.parametrize(
    "metadata", ["\n  summary:\n", "\n  summary: null\n", " text\n"], ids=["blank", "null", "no-mapping"]
)
def test_a_summary_without_a_value_is_empty(metadata):
    text = f"---\nname: demo\ndescription: d\nmetadata:{metadata}---\n\nBody\n"

    assert SkillDocument(text, name="demo").summary == ""
