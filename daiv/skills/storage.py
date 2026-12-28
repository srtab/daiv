"""The ZIPs of uploaded skills, and what is left of uploads made before they were kept here."""

from __future__ import annotations

import io
import logging
import shutil
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.core.files.storage import default_storage

from core.archives import DigestArchive
from skills.conf import settings
from skills.constants import ZIPS_DIR
from skills.files import SKILL_MD, SkillContent, SkillFile, SkillFilesError, SkillSource
from skills.models import Skill

if TYPE_CHECKING:
    from collections.abc import Generator

logger = logging.getLogger("daiv.skills")


class SkillArchive(DigestArchive):
    """An uploaded skill's ZIP, unchanged: runs, pages and downloads read this one copy."""

    FOLDER = "skills"
    KIND = "skill"

    @classmethod
    def is_held(cls, digest: str) -> bool:
        """Every row counts, a personal skill's too: one file serves them all."""
        return Skill.objects.filter(archive_digest=digest).exists()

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
            logger.exception("Could not look up the skill archive %s", digest)
        return False

    @staticmethod
    def read_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
        """``info``'s content, up to the size it declares: ``ZipFile.read`` unpacks all of a member that holds more."""
        with archive.open(info) as file:
            return file.read(info.file_size)

    def skill_md(self) -> bytes:
        """Its SKILL.md alone. Raises :class:`KeyError` when it has none."""
        with zipfile.ZipFile(io.BytesIO(self.content)) as archive:
            path = next((name for name in archive.namelist() if name.partition("/")[2] == SKILL_MD), SKILL_MD)
            return self.read_member(archive, archive.getinfo(path))

    def files(self) -> dict[str, bytes]:
        """Its files by path relative to the skill's folder, without hygiene noise."""
        with zipfile.ZipFile(io.BytesIO(self.content)) as archive:
            return {path: self.read_member(archive, info) for path, info in self._members(archive).items()}

    def sizes(self) -> dict[str, int]:
        """The size each of its ``files`` declares, unpacking none."""
        with zipfile.ZipFile(io.BytesIO(self.content)) as archive:
            return {path: info.file_size for path, info in self._members(archive).items()}

    def file(self, path: str) -> bytes:
        """One of its ``files`` alone. Raises :class:`KeyError` when it has none at ``path``."""
        with zipfile.ZipFile(io.BytesIO(self.content)) as archive:
            return self.read_member(archive, self._members(archive)[path])

    @staticmethod
    def _members(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
        return {
            info.filename.partition("/")[2]: info
            for info in archive.infolist()
            if not info.is_dir() and not SkillFile.is_noise(info.filename)
        }


@dataclass(frozen=True)
class StoredSkill(SkillSource):
    """An uploaded skill's files, in the archive ``digest`` names."""

    digest: str

    def read(self) -> SkillContent:
        with self._reading() as archive:
            files = archive.files()
        if SKILL_MD not in files:
            raise SkillFilesError("its files could not be read")
        return SkillContent({path: SkillFile(content) for path, content in files.items()})

    def sizes(self) -> dict[str, int]:
        with self._reading() as archive:
            return archive.sizes()

    def read_file(self, path: str) -> bytes:
        with self._reading() as archive:
            return archive.file(path)

    def read_skill_md(self) -> str:
        with self._reading() as archive:
            content = archive.skill_md()
        return self._decode(content)

    @contextmanager
    def _reading(self) -> Generator[SkillArchive]:
        try:
            yield SkillArchive.load(self.digest)
        # Whatever a damaged ZIP makes ``zipfile`` or ``zlib`` raise, the skill can't load.
        except Exception as err:
            raise SkillFilesError("its files could not be read") from err


class OldUpload:
    """What an upload made before uploads moved to the media storage left in ``CUSTOM_SKILLS_PATH``: a folder, and a
    ZIP under ``.zips``. The ZIP tells it from a folder an operator mounted, so it never loads as one."""

    def __init__(self, name: str) -> None:
        root = settings.CUSTOM_SKILLS_PATH
        self._folder = None if root is None else root / name
        self._zip = None if root is None else root / ZIPS_DIR / f"{name}.zip"

    def exists(self) -> bool:
        return self._zip is not None and self._zip.is_file()

    def remove(self) -> None:
        """Remove both, the ZIP last: a folder that stays keeps the ZIP that marks it."""
        if self._folder is None or self._zip is None or not self.exists():
            return
        try:
            if self._folder.exists():
                shutil.rmtree(self._folder)
            self._zip.unlink()
        except OSError:
            # Safe to continue: whatever is left never loads.
            logger.exception("Could not remove the old upload at '%s'", self._folder)
