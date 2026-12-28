from __future__ import annotations

import logging

import pytest

from core.file_viewer import FileSet, FileViewer, UnreadableFilesError

PNG = b"\x89PNG\0"


class _Files(FileSet):
    MAIN_FILE = "MAIN.md"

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

    def page_url(self, path: str) -> str:
        return f"?file={path}"

    def raw_url(self, path: str) -> str | None:
        return None if "\n" in path else f"/raw/{path}"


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
