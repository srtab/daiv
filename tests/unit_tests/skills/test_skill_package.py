from __future__ import annotations

import io
import zipfile
from unittest.mock import patch

import pytest
from skills.constants import MAX_FILES, MAX_PER_FILE_BYTES
from skills.services import SkillPackage, SkillValidationError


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
        ({"top_level_overrides": ["foo", "bar"]}, "not_one_folder"),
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


def test_bad_zip_bytes(caplog):
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(b"not a zip"))
    assert exc.value.code == "bad_zip"
    assert "BadZipFile" in caplog.text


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
    assert exc.value.code == "not_one_folder"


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


def test_a_file_that_cannot_be_read_is_rejected_and_logged(caplog):
    data = bytearray(_raw_zip([_valid_skill_md(), ("demo/a.md", b"UNIQUE CONTENT")]))
    data[data.index(b"UNIQUE CONTENT")] ^= 1

    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(bytes(data)))
    assert exc.value.code == "unreadable_file"
    assert "'demo/a.md'" in caplog.text


@pytest.mark.parametrize("compression", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_a_file_that_could_unpack_without_bound_is_rejected_before_any_is_read(compression):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        archive.writestr("demo/a.md", b"x")

    with patch("skills.services.SkillArchive.read_member") as read:
        refusal = _refusal(buffer.getvalue())

    assert (refusal.code, refusal.reason) == (
        "unsupported_compression",
        "<code>demo/a.md</code> is compressed in a way DAIV can’t read. Zip the folder again.",
    )
    read.assert_not_called()


DAMAGED = "This isn’t a ZIP file, or it’s damaged."
OUTSIDE = "is a link or points outside the folder. Remove it and zip the folder again."
FRONTMATTER = (
    "SKILL.md must start with a block between two <code>---</code> lines that sets <code>name</code> and "
    "<code>description</code>."
)


def _refusal(data: bytes) -> SkillValidationError:
    with pytest.raises(SkillValidationError) as exc:
        SkillPackage.inspect(io.BytesIO(data))
    return exc.value


def _skill_md(frontmatter: str) -> tuple[str, bytes]:
    return "demo/SKILL.md", f"---\n{frontmatter}\n---\nbody\n".encode()


def _link() -> bytes:
    info = zipfile.ZipInfo("demo/link")
    info.external_attr = (0o120000 | 0o777) << 16
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(*_valid_skill_md())
        archive.writestr(info, b"../target")
    return buffer.getvalue()


def _with(*entries: tuple[str, bytes]) -> bytes:
    return _raw_zip([_valid_skill_md(), *entries])


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        pytest.param(b"not a zip", DAMAGED, id="not-a-zip"),
        pytest.param(_with(("demo/a.md", b"x"), ("demo/a.md/b.md", b"x")), DAMAGED, id="file-and-folder"),
        pytest.param(
            _with(("demo/big.txt", b"a" * (MAX_PER_FILE_BYTES + 1))),
            "<code>demo/big.txt</code> is over 1 MB, the most one file can be.",
            id="file-size",
        ),
        pytest.param(
            _with(*((f"demo/{number}.md", b"x") for number in range(MAX_FILES))),
            "The ZIP has over 200 files, the most a skill can hold.",
            id="file-count",
        ),
        pytest.param(
            _raw_zip([("SKILL.md", b"x")]), "Put the skill in one folder, then zip that folder.", id="no-folder"
        ),
        pytest.param(
            _with(("other/a.md", b"x")), "Put the skill in one folder, then zip that folder.", id="two-folders"
        ),
        pytest.param(
            _raw_zip([("My Skill/SKILL.md", b"x")]),
            "<code>My Skill</code> can’t be a skill’s name. Use up to 63 lowercase letters, digits and hyphens, and "
            "don’t start with a hyphen.",
            id="folder-name",
        ),
        pytest.param(
            _raw_zip([("demo/a.md", b"x")]),
            "<code>demo/SKILL.md</code> is missing. Every skill needs one.",
            id="no-skill-md",
        ),
        pytest.param(
            _raw_zip([("demo/SKILL.md", b"\xff\xfe")]),
            "<code>demo/SKILL.md</code> isn’t saved as UTF-8 text.",
            id="not-utf8",
        ),
        pytest.param(_raw_zip([("demo/SKILL.md", b"no block")]), FRONTMATTER, id="no-frontmatter"),
        pytest.param(_raw_zip([_skill_md("- a list")]), FRONTMATTER, id="frontmatter-no-mapping"),
        pytest.param(
            _raw_zip([_skill_md("name: demo\ndescription: d\nmetadata: [un")]),
            f"{FRONTMATTER} Line <code>4</code> isn’t valid.",
            id="yaml-error",
        ),
        pytest.param(
            _raw_zip([_skill_md("a: &a [x]\nname: [*a, *a]")]),
            f"{FRONTMATTER} Line <code>3</code> isn’t valid.",
            id="yaml-alias",
        ),
        pytest.param(_raw_zip([("demo/SKILL.md", b"---" + b"\n" * 1_000_000)]), FRONTMATTER, id="only-line-breaks"),
        pytest.param(_raw_zip([_skill_md("released: 2026-13-01")]), FRONTMATTER, id="yaml-impossible-date"),
        pytest.param(_raw_zip([_skill_md("a: " + "[" * 5000)]), FRONTMATTER, id="yaml-too-nested"),
        pytest.param(_raw_zip([_skill_md("a: !!bool maybe")]), FRONTMATTER, id="yaml-impossible-boolean"),
        pytest.param(_raw_zip([_skill_md("a: !!int ''")]), FRONTMATTER, id="yaml-empty-number"),
        pytest.param(_raw_zip([_skill_md("a: !!timestamp soon")]), FRONTMATTER, id="yaml-no-timestamp"),
        pytest.param(
            _raw_zip([_skill_md("description: d")]), "SKILL.md doesn’t set a <code>name</code>.", id="no-name"
        ),
        pytest.param(
            _raw_zip([_skill_md("name: other\ndescription: d")]),
            "The folder is <code>demo</code>, but SKILL.md says <code>other</code>. Make them the same.",
            id="name-differs",
        ),
        pytest.param(
            _raw_zip([_skill_md("name: demo")]),
            "SKILL.md doesn’t set a <code>description</code>. The agent needs it to know when to use the skill.",
            id="no-description",
        ),
        pytest.param(
            _raw_zip([_skill_md(f"name: demo\ndescription: {'x' * 1025}")]),
            "The description is over 1,024 characters. Shorten it.",
            id="long-description",
        ),
        pytest.param(
            _with(("demo/run.exe", b"x")),
            "<code>demo/run.exe</code> isn’t a file type a skill can hold. Remove it and zip the folder again.",
            id="file-type",
        ),
        pytest.param(
            _with(("demo/.env", b"x")),
            "<code>demo/.env</code> is hidden. Remove it and zip the folder again.",
            id="hidden",
        ),
        pytest.param(_link(), f"<code>demo/link</code> {OUTSIDE}", id="link"),
        pytest.param(_with(("demo/../a.md", b"x")), f"<code>demo/../a.md</code> {OUTSIDE}", id="outside"),
        pytest.param(
            _with(("demo/1/2/3/4/5/6/7/8/a.md", b"x")),
            "<code>demo/1/2/3/4/5/6/7/8/a.md</code> is more than 8 folders deep.",
            id="too-deep",
        ),
        pytest.param(
            _with((f"demo/{'a' * 300}.md", b"x")),
            f"<code>demo/{'a' * 300}.md</code> has a name that’s too long. Shorten it and zip the folder again.",
            id="long-name",
        ),
    ],
)
def test_a_refusal_names_what_is_wrong_and_what_to_do(data, reason):
    assert _refusal(data).reason == reason


def test_a_zip_over_the_limit_is_refused_before_anything_else(monkeypatch):
    monkeypatch.setattr("skills.services.MAX_ZIP_BYTES", 5)

    assert _refusal(b"not a zip").reason == "The ZIP is over 5 MB, the most a skill can hold."


def test_files_over_the_unpacked_limit_are_refused(monkeypatch):
    monkeypatch.setattr("skills.services.MAX_UNPACKED_BYTES", 10)

    assert _refusal(_with()).reason == "The files take over 25 MB once unpacked, the most a skill can hold."


def test_a_password_is_refused_before_any_file_is_read():
    data = bytearray(_with(("demo/a.md", b"x"), ("elsewhere.exe", b"x")))
    data[data.index(b"demo/a.md") - 30 + 6] |= 1
    data[data.rindex(b"demo/a.md") - 46 + 8] |= 1

    refusal = _refusal(bytes(data))

    assert (refusal.code, refusal.reason) == ("encrypted", "The ZIP has a password. Zip the folder again without one.")


def test_a_name_from_the_zip_is_escaped():
    reason = _refusal(_with(("demo/<b>{path}</b>.exe", b"x"))).reason

    assert reason.startswith("<code>demo/&lt;b&gt;{path}&lt;/b&gt;.exe</code> ")


def test_a_description_keeps_only_what_the_database_can_hold():
    package = SkillPackage.inspect(io.BytesIO(_raw_zip([_skill_md('name: demo\ndescription: " a\\0b\\ud800c "')])))

    assert package.description == "abc"
