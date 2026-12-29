from __future__ import annotations

import io
import tarfile
from typing import TYPE_CHECKING, Self

from core.archives import DigestArchive
from plugins.models import PluginVersion
from plugins.sources import PluginFile

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path


class PluginArchive(DigestArchive):
    """One version's files as a tar that is the same, byte for byte, whenever the files are.

    It is uncompressed, since a compressed one would change with the zlib that wrote it.
    """

    FOLDER = "plugins"
    KIND = "plugin"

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
    def is_held(cls, digest: str) -> bool:
        return PluginVersion.objects.filter(archive_digest=digest).exists()

    def files(self, under: str = "") -> dict[str, PluginFile]:
        """The files it was built from, by path: those whose path starts with ``under``."""
        with tarfile.open(fileobj=io.BytesIO(self.content)) as tar:
            return {
                member.name: PluginFile(file.read(), executable=bool(member.mode & 0o100))
                for member in tar
                if member.isfile() and member.name.startswith(under) and (file := tar.extractfile(member)) is not None
            }

    def extract(self, directory: Path) -> None:
        with tarfile.open(fileobj=io.BytesIO(self.content)) as tar:
            tar.extractall(directory, filter="data")
