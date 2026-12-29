"""A set of files DAIV didn't write, as a page shows them: a tree, and one of them open beside it.

The page's own address takes ``?file=<path>`` and answers a script's request with the open file alone
(``core/_file_viewer.html``, ``core/js/file-viewer.js``).
"""

from __future__ import annotations

import logging
from abc import abstractmethod
from dataclasses import dataclass
from functools import cached_property
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, ClassVar, NamedTuple

from django.urls import NoReverseMatch
from django.utils.http import urlencode

from core.constants import FRONTMATTER_RE
from core.untrusted_files import IMAGE_CONTENT_TYPES, guess_content_type
from core.untrusted_markdown import FileAddresses, UntrustedMarkdown

if TYPE_CHECKING:
    from collections.abc import Mapping

    from core.untrusted_markdown import RenderedMarkdown

logger = logging.getLogger("daiv.core")


class UnreadableFilesError(Exception):
    """The files of a set, or one of them, can't be read."""


class FileEntry(NamedTuple):
    path: str
    size: int
    url: str

    @property
    def name(self) -> str:
        return PurePosixPath(self.path).name

    @property
    def is_markdown(self) -> bool:
        return guess_content_type(self.path) == "text/markdown"


class FileGroup(NamedTuple):
    """The files right in one folder; ``folder`` is empty for the top."""

    folder: str
    entries: list[FileEntry]
    is_folded: bool = False


class FileSet(FileAddresses):
    """The files of one set. A subclass says where they are kept and which addresses serve them."""

    main_file: str
    """The one that is first, and open until another is picked."""

    max_shown_size: ClassVar[int | None] = None
    """A larger file, in bytes, shows its size only; ``None`` shows any."""

    max_open_count: ClassVar[int | None] = None
    """With more files than this, the folders fold, except the open file's; ``None`` never folds them."""

    is_single: bool = False
    """Whether the set is one file by nature, which needs no tree."""

    @property
    @abstractmethod
    def sizes(self) -> Mapping[str, int]:
        """Each file's size by its path. Raises :class:`UnreadableFilesError`."""

    @abstractmethod
    def read(self, path: str) -> bytes:
        """The content of ``path``, one of ``sizes``. Raises :class:`UnreadableFilesError`."""

    @property
    @abstractmethod
    def page_address(self) -> str:
        """The address of the page, which opens the main file."""

    @abstractmethod
    def _raw_address(self, path: str) -> str:
        """The address that serves ``path`` as it is, as an ``InertFileResponse``. Raises ``NoReverseMatch`` when no
        address can hold it."""

    def page_url(self, path: str) -> str:
        return self.page_address if path == self.main_file else f"{self.page_address}?{urlencode({'file': path})}"

    def raw_url(self, path: str) -> str | None:
        """Where ``path`` is served as it is; ``None`` when no address can hold it."""
        try:
            return self._raw_address(path)
        except NoReverseMatch:
            # A file's name can hold a line break, which a URL's ``path`` doesn't match.
            return None

    def has(self, path: str) -> bool:
        return path in self.sizes

    def content_type(self, path: str) -> str:
        return guess_content_type(path)

    def markdown_body(self, text: str) -> str:
        """The Markdown file ``text`` without its frontmatter."""
        return FRONTMATTER_RE.sub("", text, count=1)

    def is_too_big(self, path: str) -> bool:
        return self.max_shown_size is not None and self.sizes.get(path, 0) > self.max_shown_size

    def image_url(self, path: str) -> str | None:
        is_image = self.content_type(path) in IMAGE_CONTENT_TYPES
        return self.raw_url(path) if is_image and not self.is_too_big(path) else None


class FileViewer:
    """What the page shows of ``files`` with ``path`` open, or their main one when it is empty."""

    def __init__(self, files: FileSet, path: str = "") -> None:
        self._files = files
        self._path = path or files.main_file

    @property
    def main_file(self) -> str:
        return self._files.main_file

    @cached_property
    def groups(self) -> list[FileGroup]:
        """The tree: the main file, the others at the top, then folder by folder; empty for a single file,
        and when they can't be listed."""
        if self._files.is_single:
            return []
        folders: dict[str, list[FileEntry]] = {"": []}
        for path in sorted(self._sizes, key=lambda path: (path != self._files.main_file, path)):
            folder = "" if "/" not in path else path.rpartition("/")[0]
            folders.setdefault(folder, []).append(FileEntry(path, self._sizes[path], self._files.page_url(path)))
        opened = self._path.rpartition("/")[0]
        return [
            FileGroup(folder, folders[folder], self.folds_folders and folder != opened)
            for folder in sorted(folders)
            if folders[folder]
        ]

    @property
    def folds_folders(self) -> bool:
        return self._files.max_open_count is not None and self.count > self._files.max_open_count

    @property
    def count(self) -> int:
        return len(self._sizes)

    @cached_property
    def open(self) -> OpenFile:
        content = None
        if self._path in self._sizes:
            if self._files.is_too_big(self._path):
                return OpenFile(self._path, None, self._files, unread_size=self._sizes[self._path])
            try:
                content = self._files.read(self._path)
            except UnreadableFilesError:
                logger.exception("Could not read %r for its page", self._path)
        return OpenFile(self._path, content, self._files)

    @cached_property
    def _sizes(self) -> Mapping[str, int]:
        try:
            return self._files.sizes
        except UnreadableFilesError:
            logger.exception("Could not list the files of a page")
            return {}


@dataclass(frozen=True)
class OpenFile:
    """File ``path`` of ``files``; its ``content`` is ``None`` when there is no such file, or it can't be read. One too
    big to show has its ``unread_size`` instead."""

    FOLD_OVER_LINES: ClassVar[int] = 60

    path: str
    content: bytes | None
    files: FileSet
    unread_size: int | None = None

    @property
    def is_readable(self) -> bool:
        return self.content is not None or self.unread_size is not None

    @property
    def size(self) -> int:
        return len(self.content or b"") if self.unread_size is None else self.unread_size

    @property
    def image_url(self) -> str | None:
        return self.files.image_url(self.path) if self.is_readable else None

    @cached_property
    def text(self) -> str | None:
        """``None`` for an image, and for content that isn't text."""
        if self.content is None or self.image_url or b"\0" in self.content:
            return None
        try:
            return self.content.decode("utf-8-sig")
        except UnicodeDecodeError:
            return None

    @property
    def line_count(self) -> int:
        return len((self.text or "").splitlines())

    @cached_property
    def markdown(self) -> RenderedMarkdown | None:
        """Formatted, without its frontmatter; ``None`` when it isn't Markdown, or has to show as plain text."""
        if self.text is None or self.files.content_type(self.path) != "text/markdown":
            return None
        source = UntrustedMarkdown(self.files.markdown_body(self.text), path=self.path, addresses=self.files)
        return source.render(fold=self.line_count > self.FOLD_OVER_LINES)
