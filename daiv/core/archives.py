"""Files kept once under the digest of their content, however many rows hold them."""

from __future__ import annotations

import hashlib
import logging
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, ClassVar, Self

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection, transaction

if TYPE_CHECKING:
    from django.core.files import File

logger = logging.getLogger("daiv.core")


class DigestArchive(ABC):
    """One archive in the default storage, named by its SHA-384.

    A subclass names its ``FOLDER`` and what it is (``KIND``, for messages), and says which archives rows still hold.
    """

    FOLDER: ClassVar[str]
    KIND: ClassVar[str]

    def __init__(self, content: bytes) -> None:
        self.content = content
        self.digest = hashlib.sha384(content).hexdigest()

    @classmethod
    def load(cls, digest: str) -> Self:
        """The stored archive ``digest`` names.

        Raises :class:`ValueError` when the store holds other content under that name.
        """
        with cls.open(digest) as file:
            archive = cls(file.read())
        if archive.digest != digest:
            raise ValueError(f"The stored {cls.KIND} archive {digest} holds other content")
        return archive

    @classmethod
    def open(cls, digest: str) -> File:
        return default_storage.open(cls.key(digest))

    @classmethod
    def key(cls, digest: str) -> str:
        return f"{cls.FOLDER}/{digest}"

    @classmethod
    def is_missing(cls, digest: str) -> bool:
        """Whether the store has no such file. A store that can't be read doesn't say so, and the file counts as there.

        ``Storage.exists`` would not do: it answers ``False`` for a file it may not look at.
        """
        if not digest:
            return True
        try:
            default_storage.size(cls.key(digest))
        except FileNotFoundError:
            return True
        except OSError:
            logger.exception("Could not look up the %s archive %s", cls.KIND, digest)
        return False

    @classmethod
    @abstractmethod
    def is_held(cls, digest: str) -> bool:
        """Whether any row still holds the archive ``digest`` names."""

    @staticmethod
    def _lock(digest: str) -> None:
        """Keep another transaction's store or deletion of ``digest`` waiting until this one ends."""
        if connection.vendor != "postgresql":
            return
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [int.from_bytes(bytes.fromhex(digest)[:8], signed=True)])

    @classmethod
    def delete_unused(cls, digest: str) -> None:
        """Delete the stored archive ``digest`` names, unless a row still holds it."""
        try:
            with transaction.atomic():
                cls._lock(digest)
                if not cls.is_held(digest):
                    default_storage.delete(cls.key(digest))
        except Exception:
            # Safe to continue: the row is gone already, and only its file is left behind.
            logger.exception("Could not delete the %s archive %s", cls.KIND, digest)

    def store(self) -> None:
        """Keep the archive under its digest, once however many rows hold it.

        Record the row that holds it in the same transaction: until that ends, :meth:`delete_unused` waits.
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
