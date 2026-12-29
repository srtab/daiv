from __future__ import annotations

import io
import zipfile

import pytest
from skills.constants import MAX_FILES, MAX_PER_FILE_BYTES
from skills.services import SkillPackage, SkillValidationError  # noqa: F401


def test_valid_zip_inspects_cleanly(build_skill_zip):
    data = build_skill_zip(skill_name="demo", description="A demo skill")
    pkg = SkillPackage.inspect(io.BytesIO(data))

    assert pkg.name == "demo"
    assert pkg.description == "A demo skill"
    assert pkg.file_count == 1  # just SKILL.md
    assert pkg.zip_size_bytes == len(data)


def test_valid_zip_with_extra_files(build_skill_zip):
    data = build_skill_zip(
        skill_name="demo",
        description="A demo",
        extra_files={"scripts/foo.py": b"print('hi')\n", "references/x.md": b"# Note\n"},
    )
    pkg = SkillPackage.inspect(io.BytesIO(data))

    assert pkg.file_count == 3


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"omit_skill_md": True, "extra_files": {"scripts/foo.py": b"# placeholder\n"}}, "missing_skill_md"),
        ({"top_level_overrides": ["foo", "bar"]}, "multiple_top_level_dirs"),
        ({"skill_name": "UPPER_CASE"}, "bad_skill_name"),
        ({"skill_name": "0-good"}, None),  # leading digit is fine
    ],
)
def test_structural_validation(build_skill_zip, kwargs, code):
    data = build_skill_zip(**kwargs)
    if code is None:
        SkillPackage.inspect(io.BytesIO(data))  # no error
        return
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == code


def _raw_zip(entries: list[tuple[str, bytes]]) -> bytes:
    """Helper local to this module for tests that bypass the normal skill layout."""
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for path, data in entries:
            zf.writestr(path, data)
    return buf.getvalue()


def test_frontmatter_missing_block():
    data = _raw_zip([("demo/SKILL.md", b"no frontmatter here\n")])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "missing_frontmatter"


def test_frontmatter_name_mismatch():
    data = _raw_zip([("demo/SKILL.md", b"---\nname: other\ndescription: d\n---\nbody\n")])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "name_mismatch"


def test_frontmatter_missing_description():
    data = _raw_zip([("demo/SKILL.md", b"---\nname: demo\n---\nbody\n")])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "missing_description"


def test_bad_yaml_in_frontmatter():
    data = _raw_zip([("demo/SKILL.md", b"---\n: : not yaml\n---\nbody\n")])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "bad_frontmatter_yaml"


def test_bad_zip_bytes():
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(b"not a zip"))
    assert exc.value.code == "bad_zip"


def test_non_utf8_skill_md_rejected():
    bad_bytes = b"---\nname: demo\ndescription: \xff\xfe not utf-8 \xc3\x28\n---\nbody\n"
    data = _raw_zip([("demo/SKILL.md", bad_bytes)])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "bad_skill_md_encoding"


def _valid_skill_md() -> tuple[str, bytes]:
    return ("demo/SKILL.md", b"---\nname: demo\ndescription: d\n---\nbody\n")


def test_path_traversal_rejected():
    data = _raw_zip([_valid_skill_md(), ("demo/../escaped.txt", b"x")])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "unsafe_path"


def test_absolute_path_rejected():
    data = _raw_zip([_valid_skill_md(), ("/abs/path.txt", b"x")])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "unsafe_path"


def test_windows_drive_path_rejected():
    data = _raw_zip([_valid_skill_md(), ("C:/x.txt", b"x")])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "unsafe_path"


def test_symlink_rejected():
    # External attrs encode the unix file mode in the high 16 bits.
    # 0o120000 == S_IFLNK.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(*_valid_skill_md())
        info = zipfile.ZipInfo("demo/link")
        info.external_attr = (0o120000 | 0o777) << 16
        zf.writestr(info, b"../target")
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(buf.getvalue()))
    assert exc.value.code == "symlink"


def test_disallowed_suffix_rejected():
    data = _raw_zip([_valid_skill_md(), ("demo/payload.exe", b"x")])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "disallowed_suffix"


def test_forbidden_path_part_skipped():
    """``__pycache__`` and ``.pyc`` files are hygiene noise — silently dropped
    instead of rejecting the whole zip. The remaining content must validate
    normally and the file_count must exclude the dropped entries."""
    data = _raw_zip([
        _valid_skill_md(),
        ("demo/scripts/foo.py", b"print('ok')\n"),
        ("demo/scripts/__pycache__/foo.cpython-314.pyc", b"\x00bytecode"),
        ("demo/scripts/bar.pyc", b"\x00bytecode"),
    ])
    pkg = SkillPackage.inspect(io.BytesIO(data))
    assert pkg.name == "demo"
    # SKILL.md + scripts/foo.py — the two noise entries dropped.
    assert pkg.file_count == 2


@pytest.mark.parametrize(
    "name",
    [
        "demo/.env/secrets.json",  # hidden dir as middle segment
        "demo/.aws/credentials.txt",
        "demo/.ssh/id_rsa.txt",
        "demo/.dotfile.md",  # hidden leaf
    ],
)
def test_hidden_path_segment_rejected(name):
    data = _raw_zip([_valid_skill_md(), (name, b"x")])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "hidden_path_part"


def test_path_too_deep_rejected():
    deep = "demo/" + "/".join(f"d{i}" for i in range(9)) + "/x.md"
    data = _raw_zip([_valid_skill_md(), (deep, b"x")])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "path_too_deep"


def test_per_file_too_large_rejected():
    big = b"a" * (MAX_PER_FILE_BYTES + 1)
    data = _raw_zip([_valid_skill_md(), ("demo/big.txt", big)])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "per_file_too_large"


def test_too_many_files_rejected():
    entries = [_valid_skill_md()]
    for i in range(MAX_FILES + 1):
        entries.append((f"demo/f{i}.md", b"x"))
    data = _raw_zip(entries)
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "too_many_files"


def test_unpacked_total_too_large_rejected():
    # 26 files * 1 MiB each = 26 MiB unpacked, exceeding the 25 MiB cap.
    # Use ZIP_DEFLATED so the zip bytes stay under MAX_ZIP_BYTES while the
    # unpacked total exceeds MAX_UNPACKED_BYTES.
    chunk = b"a" * MAX_PER_FILE_BYTES
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(*_valid_skill_md())
        for i in range(26):
            zf.writestr(f"demo/f{i}.txt", chunk)
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(buf.getvalue()))
    assert exc.value.code == "unpacked_too_large"


def test_zip_too_large(build_skill_zip, monkeypatch):
    data = build_skill_zip(skill_name="demo", description="A demo skill")
    monkeypatch.setattr("skills.services.MAX_ZIP_BYTES", len(data) - 1)
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "zip_too_large"


def test_zip_at_max_size_is_accepted(build_skill_zip, monkeypatch):
    data = build_skill_zip(skill_name="demo", description="A demo skill")
    monkeypatch.setattr("skills.services.MAX_ZIP_BYTES", len(data))
    assert SkillPackage.inspect(io.BytesIO(data)).name == "demo"


def test_skill_md_at_zip_root():
    data = _raw_zip([("SKILL.md", b"---\nname: demo\ndescription: d\n---\nbody\n")])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "no_top_level_dir"


def test_frontmatter_not_a_mapping():
    data = _raw_zip([("demo/SKILL.md", b"---\n- name: demo\n- description: d\n---\nbody\n")])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "bad_frontmatter_type"


def test_frontmatter_missing_name():
    data = _raw_zip([("demo/SKILL.md", b"---\ndescription: d\n---\nbody\n")])
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    assert exc.value.code == "missing_name"


def _skill_with_description(description: str) -> bytes:
    return _raw_zip([("demo/SKILL.md", f"---\nname: demo\ndescription: {description}\n---\nbody\n".encode())])


def test_description_of_1024_characters_is_accepted():
    pkg = SkillPackage.inspect(io.BytesIO(_skill_with_description("x" * 1024)))
    assert pkg.description == "x" * 1024


def test_description_of_1025_characters_is_too_long():
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(_skill_with_description("x" * 1025)))
    assert exc.value.code == "description_too_long"


@pytest.mark.parametrize(
    ("entries", "code"),
    [
        pytest.param([("demo/a.md", b"x"), ("demo/a.md/b.md", b"x")], "path_conflict", id="file-and-directory"),
        pytest.param([("demo/a.md/b.md", b"x"), ("demo//a.md", b"x")], "path_conflict", id="empty-segment"),
        pytest.param([(f"demo/{'é' * 127}.md", b"x")], "path_segment_too_long", id="long-segment"),
    ],
)
def test_paths_that_cannot_be_unpacked_are_rejected(entries, code):
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(_raw_zip([_valid_skill_md(), *entries])))
    assert exc.value.code == code


def test_the_longest_segment_a_filesystem_takes_is_accepted():
    package = SkillPackage.inspect(io.BytesIO(_raw_zip([_valid_skill_md(), (f"demo/{'a' * 252}.md", b"x")])))

    assert package.file_count == 2


@pytest.mark.parametrize("damage", ["checksum", "encrypted", "unsupported-compression"])
def test_a_file_that_cannot_be_read_is_rejected(damage):
    data = bytearray(_raw_zip([_valid_skill_md(), ("demo/a.md", b"UNIQUE CONTENT")]))
    local = data.index(b"demo/a.md") - 30
    central = data.rindex(b"demo/a.md") - 46
    if damage == "checksum":
        data[data.index(b"UNIQUE CONTENT")] ^= 1
    elif damage == "encrypted":
        data[local + 6] |= 1
        data[central + 8] |= 1
    else:
        data[local + 8] = data[central + 10] = 99

    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(bytes(data)))
    assert exc.value.code == "unreadable_file"
