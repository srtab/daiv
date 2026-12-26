"""Fetches a plugin from an https archive with a known SHA-256, and unpacks it in memory.

The download connects to public hosts only, redirects included, and sends no credential. Nothing is unpacked until its
SHA-256 matches, and no entry is ever written to a path the archive names.
"""

from __future__ import annotations

import asyncio
import bz2
import gzip
import hashlib
import io
import logging
import lzma
import posixpath
import re
import stat
import tarfile
import zipfile
import zlib
from compression import zstd
from typing import TYPE_CHECKING, ClassVar

from asgiref.sync import async_to_sync, sync_to_async

from core.ssrf import PublicOnlyRouting
from plugins.conf import settings
from plugins.reasons import Code, PluginRefusedError
from plugins.sources import ArchiveSource, FetchedPlugin, FileTree, PluginFile, SourceFetcher, TreeEntry

if TYPE_CHECKING:
    from collections.abc import Callable

    import httpx

logger = logging.getLogger("daiv.plugins")


class ArchiveFetcher(SourceFetcher[ArchiveSource]):
    """Fetches one plugin from an archive."""

    POLL_SECONDS = 0.2
    MAX_REDIRECTS = 10

    def fetch(self) -> FetchedPlugin:
        """The archive's files, under its SHA-256.

        Raises :class:`PluginRefusedError` when the source is refused or the fetch is stopped.
        """
        data = async_to_sync(self._watched_download)()
        if hashlib.sha256(data).hexdigest() != self.source.sha256:
            raise PluginRefusedError(Code.DIGEST_MISMATCH)
        root, files = ArchiveReader(data, check=self.check).read()
        return FetchedPlugin(
            commit=self.source.sha256, files=files, folder_name=posixpath.basename(root) or self.source.folder_name
        )

    async def _watched_download(self) -> bytes:
        download = asyncio.create_task(self._download())
        try:
            while not download.done():
                await sync_to_async(self._watch.check)()
                await asyncio.wait({download}, timeout=self.POLL_SECONDS)
            return download.result()
        finally:
            download.cancel()
            await asyncio.wait({download})

    async def _download(self) -> bytes:
        import httpx

        # Raw bytes, since the SHA-256 is of the file: an encoded transfer would change them.
        headers = {"Accept-Encoding": "identity"}
        client = httpx.AsyncClient(
            **PublicOnlyRouting(httpx.AsyncHTTPTransport).client_options(),
            headers=headers,
            timeout=settings.FETCH_TIMEOUT_SECONDS,
        )
        try:
            async with client:
                url = httpx.URL(self.source.url)
                for _ in range(self.MAX_REDIRECTS + 1):
                    async with client.stream("GET", url) as response:
                        if response.next_request is None:
                            return await self._body(response)
                        url = response.next_request.url
                    client.cookies.clear()
                    if url.scheme != "https" or url.userinfo:
                        raise self._not_found("it redirects to a URL DAIV does not follow")
                raise self._not_found("it redirects too many times")
        except (httpx.HTTPError, httpx.InvalidURL, OSError) as err:
            raise self._not_found(f"{type(err).__name__}: {err}") from None

    async def _body(self, response: httpx.Response) -> bytes:
        if response.status_code != 200:
            raise self._not_found(f"the server answered {response.status_code}")
        body = bytearray()
        async for chunk in response.aiter_raw():
            body += chunk
            if len(body) > ArchiveReader.max_bytes():
                raise PluginRefusedError.too_large()
        return bytes(body)

    def _not_found(self, problem: str) -> PluginRefusedError:
        logger.warning("Could not download the plugin source %s: %s", self.source.label, problem)
        return PluginRefusedError(Code.NOT_FOUND)


class ArchiveReader:
    """Reads the files of a tar, compressed or not, or a zip.

    Args:
        data: The archive.
        check: Raises when the fetch must end, asked at each entry.
    """

    # A tar's headers and padding for one file, on top of its content.
    TAR_ENTRY_BYTES = 4096
    # An xz header can ask for a dictionary of 4 GiB.
    XZ_MEMORY_BYTES = 128 * 1024 * 1024
    XZ_CHUNK_BYTES = 16 * 1024
    XZ_PADDING = re.compile(rb"\0*")
    PLUGIN_FOLDERS: ClassVar[frozenset[str]] = frozenset({".claude-plugin", "skills", "commands"})
    # zipfile unpacks any other method without a limit, whatever size the entry declares.
    ZIP_METHODS: ClassVar[frozenset[int]] = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
    BROKEN: ClassVar[tuple[type[Exception], ...]] = (
        tarfile.TarError,
        zipfile.BadZipFile,
        zlib.error,
        lzma.LZMAError,
        zstd.ZstdError,
        EOFError,
        OSError,
        NotImplementedError,
        ValueError,
    )

    def __init__(self, data: bytes, *, check: Callable[[], None] = lambda: None) -> None:
        self._data = data
        self._check = check
        self._contents: dict[str, bytes] = {}
        self._entries: dict[str, TreeEntry] = {}
        self._folders: set[str] = set()
        self._total = 0

    @classmethod
    def max_bytes(cls) -> int:
        """The most an archive within the caps may take, unpacked or not."""
        return settings.MAX_BYTES + (settings.MAX_FILES + 1) * cls.TAR_ENTRY_BYTES

    def read(self) -> tuple[str, dict[str, PluginFile]]:
        """The plugin's root in the archive, empty for the archive's own, and its files by path under it: the root is
        the archive's only directory when nothing else is at its top, unless that one is a folder of the plugin's.

        Raises :class:`PluginRefusedError` for anything but a tar or a zip, and for one holding an unsafe entry or too
        much.
        """
        try:
            if zipfile.is_zipfile(io.BytesIO(self._data)) and self._data.startswith(b"PK"):
                self._read_zip()
            else:
                self._read_tar()
        except self.BROKEN:
            raise PluginRefusedError(Code.UNSUPPORTED_SOURCE) from None
        root = self._root()
        tree = FileTree()
        for path, entry in self._entries.items():
            tree.add(path.removeprefix(f"{root}/") if root else path, entry)
        sizes = {oid: len(content) for oid, content in self._contents.items()}
        files = tree.resolve(self._contents, sizes)
        return root, {
            path: PluginFile(self._contents[files[path].oid], files[path].executable) for path in sorted(files)
        }

    def _root(self) -> str:
        top = {path.partition("/")[0] for path in (*self._entries, *self._folders)}
        only = next(iter(top)) if len(top) == 1 else ""
        return "" if only in self._entries or self._is_plugin_folder(only) else only

    def _is_plugin_folder(self, folder: str) -> bool:
        """Whether ``folder`` is one a plugin keeps at its root, rather than a plugin's root that has its name."""
        if folder not in self.PLUGIN_FOLDERS:
            return False
        inner = {path.split("/")[1] for path in self._entries if path.count("/") > 1}
        # A skill may have the name of one of these folders too.
        return all(f"{folder}/{name}/SKILL.md" in self._entries for name in inner & self.PLUGIN_FOLDERS)

    def _read_tar(self) -> None:
        with tarfile.open(fileobj=io.BytesIO(self._unpacked()), mode="r:", encoding="utf-8") as archive:
            for member in archive:
                self._check()
                path = self._path(member.name)
                if member.isdir():
                    self._add_folder(path)
                elif member.issym():
                    self._add(path, self._link_target(member.linkname), link=True)
                elif member.islnk():
                    entry = self._entries.get(self._path(member.linkname))
                    if entry is None:
                        raise PluginRefusedError(Code.UNSAFE_FILES)
                    self._add_entry(path, entry)
                elif member.isreg() and not member.issparse():
                    self._make_room(member.size)
                    content = archive.extractfile(member)
                    assert content is not None
                    self._add(path, content.read(), executable=bool(member.mode & 0o100))
                else:
                    raise PluginRefusedError(Code.UNSAFE_FILES)

    def _read_zip(self) -> None:
        with zipfile.ZipFile(io.BytesIO(self._data)) as archive:
            for info in archive.infolist():
                self._check()
                if info.flag_bits & 0x1 or info.compress_type not in self.ZIP_METHODS:
                    raise PluginRefusedError(Code.UNSUPPORTED_SOURCE)
                mode = info.external_attr >> 16
                path = self._path(info.filename.removesuffix("/"))
                if info.is_dir():
                    self._add_folder(path)
                    continue
                if stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFLNK):
                    raise PluginRefusedError(Code.UNSAFE_FILES)
                self._make_room(info.file_size)
                with archive.open(info) as file:
                    # ``read()`` would unpack all of an entry that holds more than it declares.
                    content = file.read(info.file_size + 1)
                if stat.S_ISLNK(mode):
                    self._add(path, self._link_target(content.decode(errors="surrogateescape")), link=True)
                else:
                    self._add(path, content, executable=bool(mode & 0o100))

    def _unpacked(self) -> bytes:
        """The tar, decompressed up to what one within the caps can measure."""
        limit = self.max_bytes()
        stream = io.BytesIO(self._data)
        if self._data.startswith(b"\x1f\x8b"):
            tar = gzip.GzipFile(fileobj=stream).read(limit + 1)
        elif self._data.startswith(b"BZh"):
            tar = bz2.BZ2File(stream).read(limit + 1)
        elif self._data.startswith(b"\x28\xb5\x2f\xfd"):
            tar = zstd.ZstdFile(stream).read(limit + 1)
        elif self._data.startswith(b"\xfd7zXZ\x00"):
            tar = self._unxz(limit)
        else:
            tar = self._data
        if len(tar) > limit:
            raise PluginRefusedError.too_large()
        return tar

    def _unxz(self, limit: int) -> bytes:
        """The content of every xz stream, up to one byte past ``limit``: ``LZMAFile`` takes no memory limit."""
        tar = bytearray()
        position = 0
        while position < len(self._data) and len(tar) <= limit:
            self._check()
            stream = lzma.LZMADecompressor(lzma.FORMAT_XZ, memlimit=self.XZ_MEMORY_BYTES)
            while not stream.eof and len(tar) <= limit:
                chunk = self._data[position : position + self.XZ_CHUNK_BYTES] if stream.needs_input else b""
                if stream.needs_input and not chunk:
                    raise PluginRefusedError(Code.UNSUPPORTED_SOURCE)
                position += len(chunk)
                tar += stream.decompress(chunk, limit + 1 - len(tar))
            position -= len(stream.unused_data)
            if padding := self.XZ_PADDING.match(self._data, position):
                position = padding.end()
        return bytes(tar)

    @staticmethod
    def _path(name: str) -> str:
        """``name`` without the ``./`` a tar of a folder's content starts its entries with; empty for that folder."""
        path = name.removeprefix("./")
        if path == ".":
            return ""
        try:
            path.encode()
        except UnicodeEncodeError:
            raise PluginRefusedError(Code.UNSAFE_FILES) from None
        # Checked before the only top folder is taken for the root, which could be "..".
        if "\0" in path or path.startswith("/") or ".." in path.split("/"):
            raise PluginRefusedError(Code.UNSAFE_FILES)
        return path

    def _link_target(self, target: str) -> bytes:
        content = target.encode(errors="surrogateescape")
        if len(content) > FileTree.MAX_LINK_BYTES:
            raise PluginRefusedError(Code.UNSAFE_FILES)
        return content

    def _make_room(self, size: int) -> None:
        self._total += size
        if self._total > settings.MAX_BYTES:
            raise PluginRefusedError.too_large()

    def _add(self, path: str, content: bytes, *, executable: bool = False, link: bool = False) -> None:
        oid = str(len(self._contents))
        self._contents[oid] = content
        self._add_entry(path, TreeEntry(oid, executable=executable, link=link))

    def _add_entry(self, path: str, entry: TreeEntry) -> None:
        if path in self._entries:
            raise PluginRefusedError(Code.UNSAFE_FILES)
        self._entries[path] = entry
        if len(self._entries) > settings.MAX_FILES:
            raise PluginRefusedError.too_large()

    def _add_folder(self, path: str) -> None:
        if path:
            self._folders.add(path)
