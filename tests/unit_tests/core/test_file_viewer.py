from __future__ import annotations

import logging

from django.urls import NoReverseMatch

import pytest

from core.file_viewer import FileSet, FileViewer, UnreadableFilesError

PNG = b"\x89PNG\0"


class _Files(FileSet):
    main_file = "MAIN.md"

    def __init__(self, files: dict[str, bytes], *, unreadable: tuple[str, ...] = ()) -> None:
        self._files = files
        self._unreadable = unreadable

    @property
    def sizes(self) -> dict[str, int]:
        if "" in self._unreadable:
            raise UnreadableFilesError("all")
        return {path: len(content) for path, content in self._files.items()}

    def read(self, path: str) -> bytes:
        if path in self._unreadable:
            raise UnreadableFilesError(path)
        return self._files[path]

    page_address = "/set/"

    def _raw_address(self, path: str) -> str:
        if "\n" in path:
            raise NoReverseMatch
        return f"/raw/{path}"


def _open(content: bytes, path: str = "MAIN.md"):
    return FileViewer(_Files({path: content}), path).open


def test_the_tree_starts_with_the_main_file_then_goes_folder_by_folder():
    paths = ("scripts/run.py", "a.txt", "MAIN.md", "references/deep/b.md", "references/a.md")
    viewer = FileViewer(_Files(dict.fromkeys(paths, b"x")))

    assert [(group.folder, [entry.path for entry in group.entries]) for group in viewer.groups] == [
        ("", ["MAIN.md", "a.txt"]),
        ("references", ["references/a.md"]),
        ("references/deep", ["references/deep/b.md"]),
        ("scripts", ["scripts/run.py"]),
    ]
    assert (viewer.count, viewer.open.path) == (5, "MAIN.md")


@pytest.mark.parametrize(
    ("path", "unreadable"), [("nope", ()), ("../MAIN.md", ()), ("a.md", ("a.md",)), ("a.md", ("",))]
)
def test_a_file_that_can_t_be_opened_says_so_and_a_failure_is_logged(caplog, path, unreadable):
    with caplog.at_level(logging.ERROR, logger="daiv.core"):
        viewer = FileViewer(_Files({"MAIN.md": b"x", "a.md": b"x"}, unreadable=unreadable), path)

        assert not viewer.open.is_readable
        assert bool(viewer.groups) is (unreadable != ("",))

    assert bool(caplog.records) is bool(unreadable)


@pytest.mark.parametrize("content", [b"a\0b", b"\xff\xfe\xfa"])
def test_binary_data_under_a_text_name_has_a_size_only(content):
    opened = _open(content, "a.txt")

    assert (opened.is_readable, opened.text, opened.markdown, opened.size) == (True, None, None, 3)


def test_an_image_has_its_raw_address_and_no_text():
    opened = _open(b"<svg/>", "logo.svg")

    assert (opened.image_url, opened.text) == ("/raw/logo.svg", None)
    assert _open(PNG, "logo.png").image_url == "/raw/logo.png"


def test_an_image_no_address_can_hold_has_a_size_only():
    opened = _open(PNG, "a\nb.png")

    assert (opened.is_readable, opened.image_url, opened.text, opened.size) == (True, None, None, len(PNG))


def test_markdown_is_formatted_without_its_frontmatter_and_other_text_is_not():
    opened = _open("\ufeff---\nname: demo\n---\n\n# Título\n".encode())

    assert "name: demo" not in opened.markdown.opening
    assert "Título" in opened.markdown.opening
    assert _open(b"# x", "run.py").markdown is None


def test_only_a_file_over_sixty_lines_folds():
    parts = "## One\n\n## Two\n"
    short, long = ((parts + "\n" * count).encode() for count in (57, 58))

    assert (_open(short).line_count, _open(short).markdown.parts) == (60, ())
    assert (_open(long).line_count, len(_open(long).markdown.parts)) == (61, 2)


class _LimitedFiles(_Files):
    max_shown_size = 10
    max_open_count = 3


@pytest.mark.parametrize("path", ["MAIN.md", "a.txt", "logo.png"])
def test_a_file_over_the_limit_shows_its_size_and_is_not_read(path):
    files = {path: b"x" * 11}
    opened = FileViewer(_LimitedFiles(files, unreadable=(path,)), path).open

    assert (opened.is_readable, opened.size, opened.text, opened.markdown, opened.image_url) == (
        True,
        11,
        None,
        None,
        None,
    )
    assert _LimitedFiles({path: b"x" * 10}).is_too_big(path) is False
    assert _open(b"x" * 11, path).size == 11


def test_markdown_shows_no_image_over_the_limit():
    text = b"![](a.png)"

    big, small = (FileViewer(_LimitedFiles({"MAIN.md": text, "a.png": b"x" * size})).open for size in (11, 10))
    assert "<img" not in big.markdown.opening
    assert "<img" in small.markdown.opening


def test_folders_fold_only_over_the_count_and_never_the_open_files():
    files = {"MAIN.md": b"x", "docs/a.md": b"x", "scripts/b.py": b"x"}
    assert not any(group.is_folded for group in FileViewer(_LimitedFiles(files)).groups)

    many = FileViewer(_LimitedFiles({**files, "scripts/c.py": b"x"}), "docs/a.md")
    assert [(group.folder, group.is_folded) for group in many.groups if group.folder] == [
        ("docs", False),
        ("scripts", True),
    ]
    assert not FileViewer(_Files({f"d/{number}": b"x" for number in range(99)})).folds_folders


def test_a_single_file_has_no_tree_and_the_set_says_what_type_it_is():
    class Single(_Files):
        main_file = "plugin.json"
        is_single = True

        def content_type(self, path: str) -> str:
            return "text/markdown"

    viewer = FileViewer(Single({"plugin.json": b"# Tag"}))

    assert viewer.groups == []
    assert "Tag" in viewer.open.markdown.opening
