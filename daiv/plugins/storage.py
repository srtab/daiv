from __future__ import annotations

import hashlib
import io
import logging
import tarfile
from typing import TYPE_CHECKING, Self

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection, transaction

from plugins.models import PluginVersion
from plugins.sources import PluginFile

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

logger = logging.getLogger("daiv.plugins")


class PluginArchive:
    """One version's files as a tar that is the same, byte for byte, whenever the files are.

    It is uncompressed, since a compressed one would change with the zlib that wrote it.
    """

    FOLDER = "plugins"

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

    def files(self) -> dict[str, PluginFile]:
        """The files it was built from, by path."""
        with tarfile.open(fileobj=io.BytesIO(self.content)) as tar:
            return {
                member.name: PluginFile(file.read(), executable=bool(member.mode & 0o100))
                for member in tar
                if member.isfile() and (file := tar.extractfile(member)) is not None
            }

    def extract(self, directory: Path) -> None:
        with tarfile.open(fileobj=io.BytesIO(self.content)) as tar:
            tar.extractall(directory, filter="data")

    @classmethod
    def key(cls, digest: str) -> str:
        return f"{cls.FOLDER}/{digest}"

    @staticmethod
    def _lock(digest: str) -> None:
        """Keep another transaction's store or deletion of ``digest`` waiting until this one ends."""
        if connection.vendor != "postgresql":
            return
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [int.from_bytes(bytes.fromhex(digest)[:8], signed=True)])

    @classmethod
    def delete_unused(cls, digest: str) -> None:
        """Delete the stored archive ``digest`` names, unless a version still holds it."""
        try:
            with transaction.atomic():
                cls._lock(digest)
                if not PluginVersion.objects.filter(archive_digest=digest).exists():
                    default_storage.delete(cls.key(digest))
        except Exception:
            # Safe to continue: the version is gone already, and only its file is left behind.
            logger.exception("Could not delete the plugin archive %s", digest)

    def store(self) -> None:
        """Keep the archive under its digest, once however many versions hold it.

        Record the version that holds it in the same transaction: until that ends, :meth:`delete_unused` waits.
        """
        self._lock(self.digest)
        key = self.key(self.digest)
        if default_storage.exists(key):
            if default_storage.size(key) == len(self.content):
                return
            # Only a write that was cut short leaves another size under a content digest.
            default_storage.delete(key)
        stored = default_storage.save(key, ContentFile(self.content))
        if stored != key:
            default_storage.delete(stored)
