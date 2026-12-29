"""A run's skills, packed for its workspace."""

from __future__ import annotations

import io
import json
import logging
import tarfile
from typing import TYPE_CHECKING

from skills.catalog import SkillCatalog
from skills.files import SkillFile, SkillFilesError

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from skills.catalog import CatalogSkill
    from skills.files import SkillContent

logger = logging.getLogger("daiv.skills")


class SkillText:
    """What tells a skill's text in a tool's result: how each long line of the skill files starts, as written and as a
    result in JSON, such as the ``bash`` tool's, writes it."""

    LENGTH = 40

    def __init__(self) -> None:
        self._prefixes: set[str] = set()

    def add(self, content: bytes) -> None:
        try:
            lines = content.decode("utf-8").splitlines()
        except UnicodeDecodeError:
            return
        for line in lines:
            start = line.strip()[: self.LENGTH]
            # A rule such as ``-----`` is in any output.
            if len(start) == self.LENGTH and any(map(str.isalnum, start)):
                self._prefixes |= {start, json.dumps(start)[1:-1][: self.LENGTH]}

    def appears_in(self, text: str) -> bool:
        if not self._prefixes:
            return False
        return any(
            line[i : i + self.LENGTH] in self._prefixes
            for line in text.splitlines()
            for i in range(len(line) - self.LENGTH + 1)
        )


class _Part:
    """One tar.gz of the bundle."""

    # A tar's header and padding for one file, and what gzip adds to content it can't compress.
    OVERHEAD_BYTES = 2048

    def __init__(self, max_bytes: int) -> None:
        self._room = max_bytes
        self._buffer = io.BytesIO()
        # Not the default PAX, whose headers BusyBox's tar skips: a long name would be cut.
        self._tar = tarfile.open(  # noqa: SIM115
            fileobj=self._buffer, mode="w:gz", format=tarfile.GNU_FORMAT, compresslevel=1
        )

    @classmethod
    def size_of(cls, file: SkillFile) -> int:
        return len(file.content) + len(file.content) // 1000 + cls.OVERHEAD_BYTES

    def fits(self, file: SkillFile) -> bool:
        return self.size_of(file) <= self._room

    def add(self, path: str, file: SkillFile) -> None:
        info = tarfile.TarInfo(path)
        info.size = len(file.content)
        info.mode = 0o755 if file.executable else 0o644
        self._tar.addfile(info, io.BytesIO(file.content))
        self._room -= self.size_of(file)

    def close(self) -> bytes:
        self._tar.close()
        return self._buffer.getvalue()


class SkillBundle:
    """The skills that load of one run's catalog, as tar.gz parts with ``<name>/…`` at the root.

    ``warnings`` and ``text`` describe what the last :meth:`parts` packed, so they are complete once it is exhausted.
    A skill whose files can't be read is left out, logged and named in ``warnings``.
    """

    MAX_PART_BYTES = 40 * 1024 * 1024

    def __init__(self, catalog: SkillCatalog | None = None) -> None:
        self._catalog = SkillCatalog() if catalog is None else catalog
        self.warnings: list[str] = []
        self.text = SkillText()

    def parts(self) -> Iterator[bytes]:
        """The parts, each packed when asked for, so only one is in memory. A new call starts over."""
        self.warnings = [*self._catalog.warnings]
        self.text = SkillText()
        part: _Part | None = None
        for skill in self._catalog.loading.values():
            content = self._read(skill)
            for path, file in content.files.items() if content else ():
                if part is None or not part.fits(file):
                    fresh = _Part(self.MAX_PART_BYTES)
                    if not fresh.fits(file):
                        self._leave_out(skill, f"'{path}' is too large")
                        continue
                    if part is not None:
                        yield part.close()
                    part = fresh
                part.add(f"{skill.name}/{path}", file)
                self.text.add(file.content)
        if part is not None:
            yield part.close()

    def extract(self, directory: Path) -> None:
        """Unpack every part into ``directory``."""
        directory.mkdir(parents=True, exist_ok=True)
        for part in self.parts():
            with tarfile.open(fileobj=io.BytesIO(part), mode="r:gz") as tar:
                tar.extractall(directory, filter="data")

    def _read(self, skill: CatalogSkill) -> SkillContent | None:
        try:
            content = skill.source.read()
        except SkillFilesError as err:
            logger.exception("Skill '%s' is left out of the run: its files can't be read", skill.name)
            self.warnings.append(f"Cannot load skill '{skill.name}': {err}")
            return None
        for reason in content.left_out:
            self._leave_out(skill, reason)
        return content

    def _leave_out(self, skill: CatalogSkill, reason: str) -> None:
        logger.error("Skill '%s' is incomplete in the run: %s", skill.name, reason)
        self.warnings.append(f"Skill '{skill.name}' may be incomplete: {reason}")
