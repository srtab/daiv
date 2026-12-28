"""A skill's files, wherever they are kept, and what its SKILL.md says."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import yaml

from core.constants import FRONTMATTER_RE
from core.model_choice import EMPTY_CHOICE, parse_model_choice
from skills.constants import FORBIDDEN_PATH_PARTS, FORBIDDEN_SUFFIXES

if TYPE_CHECKING:
    from deepagents.middleware.skills import SkillMetadata

    from core.model_choice import ModelChoice

logger = logging.getLogger("daiv.skills")

SKILL_MD = "SKILL.md"


class SkillFilesError(Exception):
    """A skill's files can't be read. Its text is the reason, worded for the agent: no host path."""


class SkillFile(NamedTuple):
    content: bytes
    executable: bool = False

    @staticmethod
    def is_noise(path: str) -> bool:
        """Whether ``path`` is hygiene noise (``__pycache__``, ``.git``, bytecode), dropped silently."""
        return any(
            part in FORBIDDEN_PATH_PARTS or part.lower().endswith(tuple(FORBIDDEN_SUFFIXES)) for part in path.split("/")
        )


class SkillContent(NamedTuple):
    files: dict[str, SkillFile]
    """By path relative to the skill's folder."""
    left_out: tuple[str, ...] = ()
    """What could not be read beside its SKILL.md, worded for the agent: no host path."""


class SkillSource(ABC):
    """Where a skill's files are. It holds no content, so a run that keeps one pins no memory."""

    @abstractmethod
    def read(self) -> SkillContent:
        """The skill's files, without hygiene noise. Raises :class:`SkillFilesError` when it can't load."""

    @abstractmethod
    def sizes(self) -> Mapping[str, int]:
        """The size of each of its files by path, without hygiene noise. Raises :class:`SkillFilesError`."""

    @abstractmethod
    def read_file(self, path: str) -> bytes:
        """The content of ``path``, one of ``sizes``. Raises :class:`SkillFilesError` when it is none, or can't be
        read."""

    @abstractmethod
    def read_skill_md(self) -> str:
        """Its SKILL.md. Raises :class:`SkillFilesError` when that can't be read."""

    @staticmethod
    def _decode(content: bytes) -> str:
        try:
            return content.decode("utf-8")
        except UnicodeDecodeError as err:
            raise SkillFilesError("its SKILL.md is not UTF-8 text") from err


@dataclass(frozen=True)
class SkillFolder(SkillSource):
    """A built-in or mounted skill's folder."""

    path: Path

    def read(self) -> SkillContent:
        files: dict[str, SkillFile] = {}
        left_out: list[str] = []
        for path, source in self._sources(left_out).items():
            try:
                files[path] = SkillFile(source.read_bytes(), executable=bool(source.stat().st_mode & 0o100))
            except OSError as exc:
                if path == SKILL_MD:
                    raise self._unreadable(exc) from exc
                left_out.append(f"failed to load '{source.name}' ({self._reason(exc)})")
        if SKILL_MD not in files:
            raise SkillFilesError("no readable SKILL.md")
        return SkillContent(files, tuple(left_out))

    def sizes(self) -> Mapping[str, int]:
        return {path: self._size(source) for path, source in self._sources().items()}

    @classmethod
    def _size(cls, source: Path) -> int:
        """Zero, logged, when it can't be told, so one bad file doesn't hide the others."""
        try:
            return source.stat().st_size
        except OSError as exc:
            cls._reason(exc)
            return 0

    def read_file(self, path: str) -> bytes:
        try:
            return self._sources()[path].read_bytes()
        except KeyError as err:
            raise SkillFilesError("it has no such file") from err
        except OSError as exc:
            raise self._unreadable(exc) from exc

    def _sources(self, left_out: list[str] | None = None) -> Mapping[str, Path]:
        """Its files by path relative to the folder: a path someone asks for is looked up here, never joined to it.
        What can't be listed is added to ``left_out``, worded for the agent."""

        def on_error(exc: OSError) -> None:
            if Path(exc.filename) == self.path:
                raise self._unreadable(exc) from exc
            reason = self._reason(exc)
            if left_out is not None:
                left_out.append(f"failed to read a directory ({reason})")

        sources: dict[str, Path] = {}
        for root, subdirs, filenames in self.path.walk(on_error=on_error):
            subdirs[:] = sorted(subdir for subdir in subdirs if not SkillFile.is_noise(subdir))
            for filename in sorted(filenames):
                if not SkillFile.is_noise(filename):
                    sources[(root / filename).relative_to(self.path).as_posix()] = root / filename
        return sources

    def read_skill_md(self) -> str:
        if not (self.path / SKILL_MD).is_file():
            raise SkillFilesError("no readable SKILL.md")
        try:
            return self._decode((self.path / SKILL_MD).read_bytes())
        except OSError as exc:
            raise self._unreadable(exc) from exc

    @classmethod
    def _unreadable(cls, exc: OSError) -> SkillFilesError:
        return SkillFilesError(cls._reason(exc))

    @staticmethod
    def _reason(exc: OSError) -> str:
        """Why ``exc`` happened. Its ``strerror`` leaves out the host path, which goes to the log."""
        logger.warning("Could not read '%s' of a skill", exc.filename, exc_info=exc)
        return exc.strerror or type(exc).__name__


class SkillDocument:
    """What a SKILL.md says, read as the agent reads it.

    Args:
        text: The file's text.
        name: The folder it is in.
    """

    def __init__(self, text: str, *, name: str) -> None:
        self.text = text
        self._name = name

    @cached_property
    def metadata(self) -> SkillMetadata | None:
        """``None``, logged, when the agent can't load it."""
        from deepagents.middleware.skills import _parse_skill_metadata

        try:
            return _parse_skill_metadata(self.text, f"{self._name}/{SKILL_MD}", self._name)
        # It catches ``YAMLError`` only, and a value PyYAML can't convert, such as the date 2026-13-01, raises others.
        except Exception:
            logger.warning("Could not parse the SKILL.md of skill '%s'", self._name, exc_info=True)
            return None

    @property
    def summary(self) -> str:
        if self.metadata is None or (frontmatter := FRONTMATTER_RE.match(self.text)) is None:
            return ""
        # Not from ``metadata``, whose values are all text: a key without a value reads "None" there.
        extra = yaml.safe_load(frontmatter.group(1)).get("metadata")
        return str(extra.get("summary") or "").strip() if isinstance(extra, Mapping) else ""

    @property
    def declared_choice(self) -> ModelChoice:
        """The model and thinking level it declares under ``metadata``; empty when none."""
        if self.metadata is None:
            return EMPTY_CHOICE
        return parse_model_choice(
            self.metadata["metadata"], source=f"{self._name} {SKILL_MD}", log_level=logging.WARNING
        )
