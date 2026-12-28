"""Which skill of each name loads. Nothing else decides it: runs, the ``/`` menu, ``/help`` and the pages ask here."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from functools import cached_property
from itertools import groupby
from operator import attrgetter
from typing import TYPE_CHECKING, ClassVar, Self

from django.db import models

from core.model_choice import EMPTY_CHOICE
from core.models import LoadStatus
from skills.conf import settings
from skills.constants import BUILTIN_SKILLS_PATH, CODE_REVIEW_SKILL, PLAN_SKILL, SKILLS_PATH
from skills.files import SkillDocument, SkillFilesError, SkillFolder, SkillSource
from skills.models import DisabledBuiltinSkill, Skill, SkillScope
from skills.storage import OldUpload, SkillArchive, StoredSkill

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path

    from accounts.models import User
    from core.model_choice import ModelChoice

logger = logging.getLogger("daiv.skills")


class SkillOrigin(models.TextChoices):
    """Where a skill comes from; of one name, the first shared one here that can load does. A personal one loads only
    when no shared one has its name. The values are those of ``SkillInvocation.Source``."""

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
    """The origin of the skill that has its name and keeps it from loading."""
    skill_id: int | None = None
    """Its row, when uploaded."""
    owner_id: int | None = None
    """Whose it is, when personal."""
    has_files: bool = True
    """Whether an upload's ZIP is on the media volume."""
    choice: ModelChoice = EMPTY_CHOICE
    """The model and thinking level set for a personal one. A shared one's are the site entry of its name."""

    @property
    def is_personal(self) -> bool:
        return self.origin == SkillOrigin.PERSONAL

    def is_owned_by(self, user: User) -> bool:
        """Whether ``user`` may change it: ``Skill.is_owned_by``, for one without a row too."""
        return self.owner_id == user.pk if self.is_personal else user.is_admin

    def lets_set_model(self, user: User) -> bool:
        """Whether ``user`` may choose its model: whoever may change it, and an admin on a member's."""
        return user.is_admin or self.is_owned_by(user)

    def chosen(self, site_entries: Mapping[str, ModelChoice]) -> ModelChoice:
        """What someone set for it. ``site_entries`` go by name, so none is a personal skill's."""
        return self.choice if self.is_personal else site_entries.get(self.name, EMPTY_CHOICE)

    @property
    def is_shadowed(self) -> bool:
        return self.taken_by is not None

    @property
    def is_always_on(self) -> bool:
        """Whether nobody can disable it: DAIV starts every labelled issue with its own ``plan``."""
        return self.origin == SkillOrigin.BUILTIN and self.name == PLAN_SKILL

    @property
    def loads(self) -> bool:
        return self._can_load and not self.is_shadowed

    @property
    def _can_load(self) -> bool:
        return self.status == LoadStatus.ACTIVE and self.has_files

    @property
    def address(self) -> dict[str, int | str]:
        """What the URLs of its page take: an uploaded skill's row, a built-in one's name."""
        return {"name": self.name} if self.skill_id is None else {"pk": self.skill_id}

    @property
    def key(self) -> str:
        """What tells it from every other skill in an element's id."""
        return f"{self.origin.value}-{self.name if self.skill_id is None else self.skill_id}"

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

    PRECEDENCE: ClassVar[tuple[SkillOrigin, ...]] = tuple(SkillOrigin)

    entries: tuple[CatalogSkill, ...] = ()
    """Every skill, by name, then in the order in which one of a name takes it. An admin's page holds every member's
    personal ones, so several may have one name."""
    warnings: tuple[str, ...] = ()
    """What was left out and why, worded for the agent: no host path."""
    person_id: int | None = None
    """Whose personal skills load; ``None`` for nobody's."""

    @classmethod
    def for_user(cls, user_id: int | None) -> Self:
        """The skills a run that acts for ``user_id`` may load: those for everyone and their own. ``None``, for nobody,
        gives those for everyone."""
        return cls._of(Skill.objects.available_to(user_id), user_id)

    @classmethod
    def for_page(cls, viewer: User, *, name: str | None = None) -> Self:
        """The skills ``viewer`` may see: those for everyone and their own; for an admin, every member's too. With
        ``name``, no stored skill of another name is among them."""
        rows = Skill.objects.visible_to(viewer)
        return cls._of(rows if name is None else rows.filter(name=name), viewer.pk)

    @staticmethod
    def has_builtin(name: str) -> bool:
        """Whether DAIV ships a skill ``name``."""
        return any(skill.name == name for skill in FolderSkills(BUILTIN_SKILLS_PATH, SkillOrigin.BUILTIN).skills)

    @cached_property
    def loading(self) -> Mapping[str, CatalogSkill]:
        """The skill that loads in the person's runs, by name."""
        return {skill.name: skill for skill in self.entries if skill.loads and self._is_theirs(skill)}

    @property
    def loads_review(self) -> bool:
        """Whether a run asked for ``/code-review`` reviews: a shared skill of that name loads. A person's own is
        another skill."""
        skill = self.loading.get(CODE_REVIEW_SKILL)
        return skill is not None and not skill.is_personal

    def placed(self, name: str, path: str) -> CatalogSkill | None:
        """The run's skill ``name`` when ``path`` is where the run's skills are placed; ``None`` for a repository's."""
        return self.loading.get(name) if path.startswith(f"{SKILLS_PATH}/") else None

    def without_upload(self, name: str) -> CatalogSkill | None:
        """The shared skill ``name`` that loads when no uploaded one takes it."""
        namesakes = (skill for skill in self._shared_named(name) if skill.origin != SkillOrigin.UPLOADED)
        return next((skill for skill in namesakes if skill._can_load), None)

    def replaced_by(self, skill: CatalogSkill) -> CatalogSkill | None:
        """The skill that upload ``skill`` loads in place of, and that loads once ``skill`` no longer does."""
        if skill.origin != SkillOrigin.UPLOADED or not skill.loads:
            return None
        return self.without_upload(skill.name)

    def disabled_builtin(self, name: str) -> CatalogSkill | None:
        """The built-in skill ``name`` when an admin disabled it."""
        builtin = (skill for skill in self._shared_named(name) if skill.origin == SkillOrigin.BUILTIN)
        return next((skill for skill in builtin if skill.status == LoadStatus.DISABLED), None)

    def holder(self, name: str) -> CatalogSkill | None:
        """The shared skill that keeps a personal one ``name`` from loading."""
        return self._holder(self._shared_named(name))

    def at(self, *, pk: int | None = None, name: str | None = None) -> CatalogSkill | None:
        """The skill whose page is that of upload ``pk``, or of built-in ``name``."""
        address = {"name": name} if pk is None else {"pk": pk}
        return next((skill for skill in self.with_page if skill.address == address), None)

    @property
    def with_page(self) -> tuple[CatalogSkill, ...]:
        """The skills the Skills pages show: a mounted one has no row and no page."""
        return tuple(skill for skill in self.entries if skill.origin != SkillOrigin.MOUNTED)

    @property
    def lost(self) -> tuple[CatalogSkill, ...]:
        """The skills that would load in the person's runs if the media volume still had their files."""
        return tuple(
            skill
            for skill in self.entries
            if skill.status == LoadStatus.ACTIVE
            and not skill.has_files
            and skill.taken_by is None
            and self._is_theirs(skill)
        )

    def disabled(self, name: str) -> CatalogSkill | None:
        """The Disabled skill ``name``, only when nothing of that name loads in the person's runs."""
        if name in self.loading:
            return None
        theirs = (skill for skill in self.entries if skill.name == name and self._is_theirs(skill))
        return next((skill for skill in theirs if skill.status == LoadStatus.DISABLED), None)

    def _is_theirs(self, skill: CatalogSkill) -> bool:
        """Whether ``skill`` is for everyone or the person's own."""
        if not skill.is_personal:
            return True
        return skill.owner_id is not None and skill.owner_id == self.person_id

    def _shared_named(self, name: str) -> list[CatalogSkill]:
        return [skill for skill in self.entries if skill.name == name and not skill.is_personal]

    @staticmethod
    def _holder(shared: Sequence[CatalogSkill]) -> CatalogSkill | None:
        """Of the ``shared`` skills of one name, the one that loads, else the first: a Disabled one keeps its name."""
        return next((skill for skill in shared if skill._can_load), shared[0] if shared else None)

    @classmethod
    def _of(cls, rows: Iterable[Skill], person_id: int | None) -> Self:
        folders = [FolderSkills(BUILTIN_SKILLS_PATH, SkillOrigin.BUILTIN)]
        if settings.CUSTOM_SKILLS_PATH is not None and settings.CUSTOM_SKILLS_PATH.exists():
            folders.insert(0, FolderSkills(settings.CUSTOM_SKILLS_PATH, SkillOrigin.MOUNTED))
        entries = [*cls._stored(rows), *cls._with_status(skill for folder in folders for skill in folder.skills)]
        warnings = tuple(warning for folder in reversed(folders) for warning in folder.warnings)
        return cls(tuple(cls._settle(entries)), warnings, person_id)

    @staticmethod
    def _with_status(skills: Iterable[CatalogSkill]) -> Iterable[CatalogSkill]:
        """The ``skills`` of folders, with the built-in ones an admin disabled marked so."""
        disabled = set(DisabledBuiltinSkill.objects.values_list("name", flat=True))
        for skill in skills:
            is_disabled = skill.origin == SkillOrigin.BUILTIN and skill.name in disabled
            yield replace(skill, status=LoadStatus.DISABLED) if is_disabled else skill

    @staticmethod
    def _stored(rows: Iterable[Skill]) -> Iterable[CatalogSkill]:
        for skill in rows:
            yield CatalogSkill(
                name=skill.name,
                origin=SkillOrigin.PERSONAL if skill.scope == SkillScope.USER else SkillOrigin.UPLOADED,
                description=skill.description,
                summary=skill.summary,
                status=LoadStatus(skill.status),
                skill_id=skill.pk,
                owner_id=skill.user_id,
                has_files=not SkillArchive.is_missing(skill.archive_digest),
                source=StoredSkill(skill.archive_digest),
                choice=skill.choice,
            )

    @classmethod
    def _settle(cls, skills: Iterable[CatalogSkill]) -> Iterable[CatalogSkill]:
        """``skills`` by name, each marked as taken by the shared skill that keeps it from loading."""
        ordered = sorted(
            skills, key=lambda skill: (skill.name, cls.PRECEDENCE.index(skill.origin), skill.skill_id or 0)
        )
        for _name, group in groupby(ordered, key=attrgetter("name")):
            namesakes = list(group)
            shared = [skill for skill in namesakes if not skill.is_personal]
            taken_by = None
            for skill in shared:
                yield replace(skill, taken_by=taken_by)
                if taken_by is None and skill._can_load:
                    taken_by = skill.origin
            holder = cls._holder(shared)
            for skill in namesakes[len(shared) :]:
                yield replace(skill, taken_by=holder and holder.origin)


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
