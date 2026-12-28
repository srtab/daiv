"""Which skill of each name loads. Nothing else decides it: runs, the ``/`` menu, ``/help`` and the pages ask here."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from functools import cached_property
from itertools import groupby
from operator import attrgetter
from typing import TYPE_CHECKING, Self

from django.db import models

from core.model_choice import EMPTY_CHOICE
from core.models import LoadStatus
from skills.conf import settings
from skills.constants import BUILTIN_SKILLS_PATH
from skills.files import SkillDocument, SkillFilesError, SkillFolder, SkillSource
from skills.models import Skill
from skills.storage import OldUpload, SkillArchive, StoredSkill

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from pathlib import Path

    from accounts.models import User
    from core.model_choice import ModelChoice

logger = logging.getLogger("daiv.skills")


class SkillOrigin(models.TextChoices):
    """Where a skill comes from; of one name, the first here that can load does. The values are those of
    ``SkillInvocation.Source``."""

    UPLOADED = "global"
    MOUNTED = "mounted"
    BUILTIN = "builtin"
    PERSONAL = "personal"


@dataclass(frozen=True)
class CatalogSkill:
    name: str
    origin: SkillOrigin
    description: str
    source: SkillSource = field(repr=False)
    """How to read its files."""
    summary: str = ""
    status: LoadStatus = LoadStatus.ACTIVE
    taken_by: SkillOrigin | None = None
    """The origin of the skill that has its name and loads instead."""
    skill_id: int | None = None
    """Its row, when uploaded."""
    owner_id: int | None = None
    """Whose it is, when personal."""
    has_files: bool = True
    """Whether an upload's ZIP is on the media volume."""

    @property
    def loads(self) -> bool:
        return self._can_load and self.taken_by is None

    @property
    def _can_load(self) -> bool:
        return self.status == LoadStatus.ACTIVE and self.has_files

    @property
    def address(self) -> dict[str, int | str]:
        """What the URLs of its page take: an uploaded skill's row, a built-in one's name."""
        return {"name": self.name} if self.skill_id is None else {"pk": self.skill_id}

    @property
    def declared_choice(self) -> ModelChoice:
        """The model and thinking level its SKILL.md declares; empty when none, or when it can't be read."""
        try:
            return SkillDocument(self.source.read_skill_md(), name=self.name).declared_choice
        except SkillFilesError:
            logger.warning("Could not read the declared model of skill '%s'", self.name, exc_info=True)
            return EMPTY_CHOICE


@dataclass(frozen=True)
class SkillCatalog:
    """The skills there are for one person or page, fixed once built."""

    entries: tuple[CatalogSkill, ...] = ()
    """Every skill, by name, then in the order in which one of a name takes it."""
    warnings: tuple[str, ...] = ()
    """What was left out and why, worded for the agent: no host path."""

    @classmethod
    def for_user(cls, user_id: int | None) -> Self:  # noqa: ARG003
        """The skills a run that acts for ``user_id`` may load, ``None`` for nobody: those for everyone."""
        return cls._shared()

    @classmethod
    def for_page(cls, viewer: User) -> Self:  # noqa: ARG003
        """The skills ``viewer`` may see: those for everyone."""
        return cls._shared()

    @cached_property
    def loading(self) -> Mapping[str, CatalogSkill]:
        """The skill that loads, by name."""
        return {skill.name: skill for skill in self.entries if skill.loads}

    def without_upload(self, name: str) -> CatalogSkill | None:
        """The skill ``name`` that loads when no uploaded one takes it."""
        namesakes = (skill for skill in self.entries if skill.name == name and skill.origin != SkillOrigin.UPLOADED)
        return next((skill for skill in namesakes if skill._can_load), None)

    @property
    def with_page(self) -> tuple[CatalogSkill, ...]:
        """The skills the Skills pages show: a mounted one has no row and no page."""
        return tuple(skill for skill in self.entries if skill.origin != SkillOrigin.MOUNTED)

    @property
    def lost(self) -> tuple[CatalogSkill, ...]:
        """The skills that would load if the media volume still had their files."""
        return tuple(skill for skill in self.entries if skill.status == LoadStatus.ACTIVE and not skill.has_files)

    def disabled(self, name: str) -> CatalogSkill | None:
        """The Disabled skill ``name``, only when nothing of that name loads."""
        if name in self.loading:
            return None
        return next((s for s in self.entries if s.name == name and s.status == LoadStatus.DISABLED), None)

    @classmethod
    def _shared(cls) -> Self:
        folders = [FolderSkills(BUILTIN_SKILLS_PATH, SkillOrigin.BUILTIN)]
        if settings.CUSTOM_SKILLS_PATH is not None and settings.CUSTOM_SKILLS_PATH.exists():
            folders.insert(0, FolderSkills(settings.CUSTOM_SKILLS_PATH, SkillOrigin.MOUNTED))
        entries = [*cls._uploaded(), *(skill for folder in folders for skill in folder.skills)]
        warnings = tuple(warning for folder in reversed(folders) for warning in folder.warnings)
        return cls(tuple(cls._settle(entries)), warnings)

    @staticmethod
    def _uploaded() -> Iterable[CatalogSkill]:
        for skill in Skill.objects.shared():
            yield CatalogSkill(
                name=skill.name,
                origin=SkillOrigin.UPLOADED,
                description=skill.description,
                summary=skill.summary,
                status=LoadStatus(skill.status),
                skill_id=skill.pk,
                has_files=not SkillArchive.is_missing(skill.archive_digest),
                source=StoredSkill(skill.archive_digest),
            )

    @staticmethod
    def _settle(skills: Iterable[CatalogSkill]) -> Iterable[CatalogSkill]:
        """``skills`` by name, those after the one that loads marked as taken by it."""
        precedence = list(SkillOrigin)
        ordered = sorted(skills, key=lambda skill: (skill.name, precedence.index(skill.origin)))
        for _name, namesakes in groupby(ordered, key=attrgetter("name")):
            taken_by = None
            for skill in namesakes:
                yield replace(skill, taken_by=taken_by)
                if taken_by is None and skill._can_load:
                    taken_by = skill.origin


class FolderSkills:
    """The skills in the folders directly under ``root``: the built-in ones, or those an operator mounted.

    Hidden folders, ``__pycache__`` and what an old upload left are no skills. A skill's name is its SKILL.md's, which
    its folder's may differ from.
    """

    def __init__(self, root: Path, origin: SkillOrigin) -> None:
        self._root = root
        self._origin = origin
        # A built-in skill that doesn't load is a broken deployment; a mounted one may be the operator's work in hand.
        self._log_level = logging.ERROR if origin == SkillOrigin.BUILTIN else logging.WARNING
        self.warnings: list[str] = []
        self.skills = self._read()

    def _read(self) -> tuple[CatalogSkill, ...]:
        try:
            folders = sorted(entry for entry in self._root.iterdir() if self._is_skill(entry))
        except OSError as exc:
            logger.exception("Could not read global skills root '%s'; leaving its skills out", self._root)
            self.warnings.append(f"Some global skills failed to load: {exc.strerror or type(exc).__name__}")
            return ()
        skills: dict[str, CatalogSkill] = {}
        for folder in folders:
            try:
                skill = self._skill(folder)
            except SkillFilesError as err:
                logger.log(self._log_level, "Global skill folder '%s' is left out: %s", folder, err)
                self.warnings.append(f"Cannot load skill '{folder.name}': {err}")
                continue
            if skill.name in skills:
                logger.warning("Skill folder '%s' is left out: another folder has the name %r", folder, skill.name)
                continue
            skills[skill.name] = skill
        return tuple(skills.values())

    def _is_skill(self, entry: Path) -> bool:
        if not entry.is_dir() or entry.name.startswith(".") or entry.name == "__pycache__":
            return False
        return self._origin != SkillOrigin.MOUNTED or not OldUpload(entry.name).exists()

    def _skill(self, folder: Path) -> CatalogSkill:
        source = SkillFolder(folder)
        document = SkillDocument(source.read_skill_md(), name=folder.name)
        if document.metadata is None:
            raise SkillFilesError("its SKILL.md has no valid name and description")
        name = document.metadata["name"]
        if not self._is_segment(name):
            raise SkillFilesError("its name can't be a folder's name")
        return CatalogSkill(
            name=name,
            origin=self._origin,
            description=document.metadata["description"],
            summary=document.summary,
            source=source,
        )

    @staticmethod
    def _is_segment(name: str) -> bool:
        """Whether ``name`` can only be one folder right under the skills folder."""
        return (
            name.isprintable()
            and not name.startswith(".")
            and not {"/", "\\"} & set(name)
            and len(name.encode()) <= 255
        )
