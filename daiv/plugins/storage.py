from __future__ import annotations

import hashlib
import io
import tarfile
from typing import TYPE_CHECKING, Self

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from plugins.sources import PluginFile


class PluginArchive:
    """One version's files as a tar that is the same, byte for byte, whenever the files are.

    It is uncompressed, since a compressed one would change with the zlib that wrote it.
    """

    def __init__(self, content: bytes) -> None:
        self.content = content
        self.digest = hashlib.sha384(content).hexdigest()

    @classmethod
    def build(cls, files: Mapping[str, PluginFile]) -> Self:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for path in sorted(files):
                info = tarfile.TarInfo(path)
                info.size = len(files[path].content)
                info.mode = 0o755 if files[path].executable else 0o644
                tar.addfile(info, io.BytesIO(files[path].content))
        return cls(buffer.getvalue())

    @classmethod
    def load(cls, digest: str) -> Self:
        """The stored archive ``digest`` names.

        Raises :class:`ValueError` when the store holds other content under that name.
        """
        with default_storage.open(cls.key(digest)) as file:
            archive = cls(file.read())
        if archive.digest != digest:
            raise ValueError(f"The stored plugin archive {digest} holds other content")
        return archive

    def extract(self, directory: Path) -> None:
        with tarfile.open(fileobj=io.BytesIO(self.content)) as tar:
            tar.extractall(directory, filter="data")

    @staticmethod
    def key(digest: str) -> str:
        return f"plugins/{digest}"

    def store(self) -> None:
        """Keep the archive under its digest, once however many versions hold it."""
        key = self.key(self.digest)
        if default_storage.exists(key):
            if default_storage.size(key) == len(self.content):
                return
            # Only a write that was cut short leaves another size under a content digest.
            default_storage.delete(key)
        stored = default_storage.save(key, ContentFile(self.content))
        if stored != key:
            default_storage.delete(stored)
