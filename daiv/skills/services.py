from __future__ import annotations

import io
import logging
import zipfile
from dataclasses import dataclass
from functools import lru_cache, partial
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, BinaryIO, NamedTuple

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.utils import Error as DjangoDBError
from django.utils import timezone
from django.utils.translation import gettext

import yaml

from core.model_choice import EMPTY_CHOICE, parse_model_choice
from core.site_settings import site_settings
from skills.catalog import FolderSkills, SkillOrigin
from skills.constants import (
    ALLOWED_SUFFIXES,
    BUILTIN_SKILLS_PATH,
    CODE_REVIEW_AGENTS_PATH,
    CODE_REVIEW_SKILL,
    FRONTMATTER_RE,
    MAX_FILES,
    MAX_PATH_DEPTH,
    MAX_PATH_SEGMENT_BYTES,
    MAX_PER_FILE_BYTES,
    MAX_UNPACKED_BYTES,
    MAX_ZIP_BYTES,
    SKILL_NAME_RE,
    SKILLS_PATH,
)
from skills.files import SkillDocument, SkillFile
from skills.models import Skill, SkillInvocation, SkillScope
from skills.storage import OldUpload, SkillArchive

if TYPE_CHECKING:
    from deepagents.middleware.skills import SkillsState
    from langchain.tools import ToolRuntime

    from accounts.models import User
    from core.model_choice import ModelChoice
    from core.site_settings import SiteSettings, SiteSnapshot
    from skills.catalog import CatalogSkill
    from skills.models import SkillVersion

logger = logging.getLogger("daiv.skills")


class SkillValidationError(Exception):
    """Raised when an uploaded zip fails validation."""

    def __init__(self, reason: str, code: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code


class SkillChangedError(Exception):
    """The skill that now has the name isn't the one the upload was meant to replace; nothing was stored."""


@lru_cache(maxsize=1)
def list_builtins() -> list[dict[str, str]]:
    """Return ``[{"name", "description"}, ...]`` for each skill shipped under
    ``BUILTIN_SKILLS_PATH``. Memoised — built-ins are fixed at deploy time."""
    builtins = FolderSkills(BUILTIN_SKILLS_PATH, SkillOrigin.BUILTIN).skills
    return [{"name": skill.name, "description": skill.description} for skill in builtins]


class BundledSubagent(NamedTuple):
    """A subagent shipped in a skill's folder: its charter's ``name``, the first sentence of its ``description``, and
    the model and thinking level it declares (empty when it declares none)."""

    name: str
    summary: str
    choice: ModelChoice


@lru_cache(maxsize=1)
def _code_review_detectors() -> tuple[BundledSubagent, ...]:
    detectors = []
    for charter in sorted(CODE_REVIEW_AGENTS_PATH.glob("*.md")):
        try:
            frontmatter = SkillPackage._parse_frontmatter(charter.read_text(encoding="utf-8"))
        except OSError, UnicodeDecodeError, SkillValidationError:
            logger.warning("Could not read detector charter %s", charter, exc_info=True)
            continue
        if not (name := str(frontmatter.get("name") or "").strip()):
            logger.warning("Detector charter %s has no name in its frontmatter", charter)
            continue
        summary = str(frontmatter.get("description") or "").split(". ", 1)[0].rstrip(".")
        choice = parse_model_choice(frontmatter, source=f"detector charter {charter.name}", log_level=logging.WARNING)
        detectors.append(BundledSubagent(name, summary, choice))
    return tuple(detectors)


def skill_subagents(name: str) -> tuple[BundledSubagent, ...]:
    """The subagents skill ``name`` ships, each run on its own model; only the code-review skill ships any."""
    return _code_review_detectors() if name == CODE_REVIEW_SKILL else ()


def site_model_entries(name: str, site: SiteSettings | SiteSnapshot = site_settings) -> tuple[ModelChoice, int]:
    """Skill ``name``'s site model entry (empty when unset), and how many of the subagents it ships have one; a caller
    that asks for several skills passes one ``site_settings.snapshot()``."""
    subagents = skill_subagents(name)
    subagent_models = site.agent_subagent_models if subagents else {}
    return (
        site.agent_skill_models.get(name, EMPTY_CHOICE),
        sum(1 for subagent in subagents if subagent_models.get(subagent.name)),
    )


@dataclass(frozen=True, slots=True)
class SkillPackage:
    """The validated contents of an uploaded skill zip.

    Constructed only by ``SkillPackage.inspect``. Holds the original zip bytes,
    which are stored unchanged.
    """

    name: str
    description: str
    summary: str
    zip_bytes: bytes
    zip_size_bytes: int
    file_count: int

    @classmethod
    def inspect(cls, stream: BinaryIO) -> SkillPackage:
        zip_bytes = stream.read()
        if len(zip_bytes) > MAX_ZIP_BYTES:
            raise SkillValidationError(
                gettext("zip exceeds maximum size of %(max)d bytes") % {"max": MAX_ZIP_BYTES}, code="zip_too_large"
            )

        try:
            zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
        except zipfile.BadZipFile as err:
            raise SkillValidationError(gettext("not a valid zip archive"), code="bad_zip") from err

        with zf:
            # __pycache__/*.pyc and similar hygiene noise routinely sneak into
            # uploaded zips. Drop them silently rather than refusing the whole
            # upload — they're not a security risk, the user almost always
            # wants the rest of the zip, and the agent never reads bytecode.
            infos = [i for i in zf.infolist() if not i.is_dir() and not SkillFile.is_noise(i.filename)]
            if len(infos) > MAX_FILES:
                raise SkillValidationError(
                    gettext("zip has too many files (max %(max)d)") % {"max": MAX_FILES}, code="too_many_files"
                )

            total = 0
            for info in infos:
                cls._check_entry(info)
                total += info.file_size
                if total > MAX_UNPACKED_BYTES:
                    raise SkillValidationError(
                        gettext("unpacked total exceeds %(max)d bytes") % {"max": MAX_UNPACKED_BYTES},
                        code="unpacked_too_large",
                    )

            top_level = cls._single_top_level(infos)
            if not SKILL_NAME_RE.match(top_level):
                raise SkillValidationError(
                    gettext("top-level directory name '%(name)s' is not a valid skill slug") % {"name": top_level},
                    code="bad_skill_name",
                )
            cls._check_unpacks(zf, infos)

            skill_md_path = f"{top_level}/SKILL.md"
            try:
                skill_md_bytes = SkillArchive.read_member(zf, zf.getinfo(skill_md_path))
            except KeyError as err:
                raise SkillValidationError(
                    gettext("missing %(path)s") % {"path": skill_md_path}, code="missing_skill_md"
                ) from err

            try:
                skill_md_text = skill_md_bytes.decode("utf-8")
            except UnicodeDecodeError as err:
                raise SkillValidationError(
                    gettext("%(path)s is not valid UTF-8") % {"path": skill_md_path}, code="bad_skill_md_encoding"
                ) from err
            frontmatter = cls._parse_frontmatter(skill_md_text)
            cls._require_frontmatter_fields(frontmatter, top_level)

            return cls(
                name=top_level,
                description=str(frontmatter["description"]),
                summary=SkillDocument(skill_md_text, name=top_level).summary,
                zip_bytes=zip_bytes,
                zip_size_bytes=len(zip_bytes),
                file_count=len(infos),
            )

    @staticmethod
    def _check_entry(info: zipfile.ZipInfo) -> None:
        # Symlink check on unix-mode bits in external_attr (high 16 bits)
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise SkillValidationError(
                gettext("symlinks are not permitted: %(path)s") % {"path": info.filename}, code="symlink"
            )

        name = info.filename
        if name.startswith("/") or (len(name) >= 2 and name[1] == ":"):
            raise SkillValidationError(
                gettext("absolute paths are not permitted: %(path)s") % {"path": name}, code="unsafe_path"
            )

        parts = name.split("/")
        if ".." in parts:
            raise SkillValidationError(
                gettext("path traversal is not permitted: %(path)s") % {"path": name}, code="unsafe_path"
            )

        for part in parts:
            if len(part.encode()) > MAX_PATH_SEGMENT_BYTES:
                raise SkillValidationError(
                    gettext("path has a segment longer than %(max)d bytes: %(path)s")
                    % {"path": name, "max": MAX_PATH_SEGMENT_BYTES},
                    code="path_segment_too_long",
                )
            if part.startswith("."):
                raise SkillValidationError(
                    gettext("path contains hidden segment '%(segment)s': %(path)s") % {"segment": part, "path": name},
                    code="hidden_path_part",
                )

        leaf = parts[-1]
        suffix = ""
        if "." in leaf:
            suffix = "." + leaf.rsplit(".", 1)[1].lower()

        if suffix not in ALLOWED_SUFFIXES:
            raise SkillValidationError(
                gettext("file type not permitted: %(path)s") % {"path": name}, code="disallowed_suffix"
            )

        # Depth = number of "/" in the path. "demo/foo.md" has depth 1.
        if name.count("/") > MAX_PATH_DEPTH:
            raise SkillValidationError(
                gettext("path is nested too deeply: %(path)s") % {"path": name}, code="path_too_deep"
            )

        if info.file_size > MAX_PER_FILE_BYTES:
            raise SkillValidationError(
                gettext("file '%(path)s' exceeds %(max)d bytes") % {"path": name, "max": MAX_PER_FILE_BYTES},
                code="per_file_too_large",
            )

    @staticmethod
    def _check_unpacks(zf: zipfile.ZipFile, infos: list[zipfile.ZipInfo]) -> None:
        """Refuse what a run could not unpack, since the ZIP is stored without unpacking it."""
        directories = {parent for info in infos for parent in PurePosixPath(info.filename).parents}
        for info in infos:
            if PurePosixPath(info.filename) in directories:
                raise SkillValidationError(
                    gettext("path is both a file and a directory: %(path)s") % {"path": info.filename},
                    code="path_conflict",
                )
            try:
                SkillArchive.read_member(zf, info)
            # Damage, encryption and unsupported compression each raise their own unrelated type.
            except Exception as err:
                raise SkillValidationError(
                    gettext("file can't be unpacked: %(path)s") % {"path": info.filename}, code="unreadable_file"
                ) from err

    @staticmethod
    def _single_top_level(infos: list[zipfile.ZipInfo]) -> str:
        roots: set[str] = set()
        for info in infos:
            head, sep, _ = info.filename.partition("/")
            if not sep:
                raise SkillValidationError(
                    gettext("zip contains an entry at the root with no enclosing directory"), code="no_top_level_dir"
                )
            roots.add(head)
        if len(roots) != 1:
            raise SkillValidationError(
                gettext("zip must contain exactly one top-level directory"), code="multiple_top_level_dirs"
            )
        return next(iter(roots))

    @staticmethod
    def _parse_frontmatter(content: str) -> dict:
        match = FRONTMATTER_RE.match(content)
        if not match:
            raise SkillValidationError(gettext("SKILL.md has no YAML frontmatter"), code="missing_frontmatter")
        try:
            data = yaml.safe_load(match.group(1))
        except yaml.YAMLError as err:
            raise SkillValidationError(
                gettext("SKILL.md frontmatter is not valid YAML: %(error)s") % {"error": err},
                code="bad_frontmatter_yaml",
            ) from err
        if not isinstance(data, dict):
            raise SkillValidationError(gettext("SKILL.md frontmatter must be a mapping"), code="bad_frontmatter_type")
        return data

    @staticmethod
    def _require_frontmatter_fields(data: dict, top_level: str) -> None:
        raw_name = data.get("name")
        raw_description = data.get("description")
        name = "" if raw_name is None else str(raw_name).strip()
        description = "" if raw_description is None else str(raw_description).strip()
        if not name:
            raise SkillValidationError(gettext("SKILL.md frontmatter is missing 'name'"), code="missing_name")
        if name != top_level:
            raise SkillValidationError(
                gettext("SKILL.md frontmatter name '%(name)s' does not match top-level directory '%(directory)s'")
                % {"name": name, "directory": top_level},
                code="name_mismatch",
            )
        if not description:
            raise SkillValidationError(
                gettext("SKILL.md frontmatter is missing 'description'"), code="missing_description"
            )
        if len(description) > 1024:
            raise SkillValidationError(
                gettext("SKILL.md frontmatter 'description' exceeds 1024 characters"), code="description_too_long"
            )


async def record_invocation(
    name: str,
    skill_path: str,
    runtime: ToolRuntime[Any, SkillsState],
    *,
    source: SkillInvocation.Source | None = None,
    plugin_id: int | None = None,
) -> None:
    """Persist a SkillInvocation row: which skill of ``name`` ran, in which run and call.

    The run's skills and ``skill_path`` tell which one it was, unless the caller knows the ``source``; ``plugin_id`` is
    the plugin whose skill it was.

    Telemetry failure must never abort a skill invocation, so DB and
    validation errors are logged and discarded. Invariant violations
    (missing thread_id or repository context) are logged separately — they
    indicate an architectural bug, not a transient telemetry hiccup, but
    they still cannot be allowed to block the agent.
    """
    try:
        context = runtime.context
        skill = context.skills.loading.get(name) if skill_path.startswith(f"{SKILLS_PATH}/") else None
        use = {
            "name": name,
            "source": source or _source_of(name, skill_path, skill),
            "repo_slug": context.repository.slug,
            "thread_id": runtime.config["configurable"]["thread_id"],
            "run_id": context.run_id,
            "tool_call_id": runtime.tool_call_id,
            "plugin_id": plugin_id,
        }
    except KeyError, AttributeError, TypeError:
        # TypeError: ``runtime.config`` or its "configurable" entry is None.
        logger.exception("Failed to record skill invocation for %r: missing thread_id or repository context", name)
        return
    skill_id = skill.skill_id if skill is not None else None
    try:
        try:
            await SkillInvocation.objects.acreate(**use, skill_id=skill_id)
        except IntegrityError:
            if skill_id is None:
                raise
            # The skill was deleted while the run used it.
            await SkillInvocation.objects.acreate(**use)
    except DjangoDBError, ValidationError:
        logger.exception("Failed to record skill invocation for %r", name)


def _source_of(name: str, skill_path: str, skill: CatalogSkill | None) -> SkillInvocation.Source:
    if skill is not None:
        return SkillInvocation.Source(skill.origin.value)
    # A path that doesn't look like a per-repo .agents/skills layout means a new skill location
    # appeared — surface it instead of silently lumping it into REPO.
    if "/.agents/skills/" not in skill_path:
        logger.warning("unclassified skill path %r for skill %r", skill_path, name)
    return SkillInvocation.Source.REPO


class SkillService:
    """What ``user`` may do to uploaded skills; nothing else writes their rows and ZIPs.

    Raises :class:`PermissionDenied` when they may not.
    """

    def __init__(self, user: User) -> None:
        self.user = user

    def upload(self, package: SkillPackage, *, replaces: SkillVersion | None) -> Skill:
        """Store ``package`` as the skill of its name for everyone, in place of ``replaces``, the version the person
        saw, or ``None`` when they saw none.

        Raises :class:`SkillChangedError` when another one has the name by now.
        """
        self._require_admin()
        archive = SkillArchive(package.zip_bytes)
        try:
            with transaction.atomic():
                skill = self._write(package, archive, replaces)
        except Exception:
            SkillArchive.delete_unused(archive.digest)
            raise
        return skill

    def delete(self, skill: Skill) -> None:
        """Delete ``skill``, and its ZIP once no other row holds it."""
        self._require_admin()
        if skill.scope != SkillScope.GLOBAL:
            raise PermissionDenied("Only its owner can delete a personal skill")
        with transaction.atomic():
            # Read again: a replacement since ``skill`` was loaded has another ZIP.
            stored = Skill.objects.shared().select_for_update().filter(pk=skill.pk).first()
            if stored is not None:
                stored.delete()
            transaction.on_commit(OldUpload(skill.name).remove)

    def _require_admin(self) -> None:
        if not self.user.is_admin:
            raise PermissionDenied("Only an admin can change the skills for everyone")

    def _write(self, package: SkillPackage, archive: SkillArchive, replaces: SkillVersion | None) -> Skill:
        skill = Skill.objects.shared().select_for_update().filter(name=package.name).first()
        if (skill.version if skill is not None else None) != replaces:
            raise SkillChangedError(package.name)
        archive.store()
        if skill is None:
            skill = Skill(name=package.name, scope=SkillScope.GLOBAL)
        elif skill.archive_digest and skill.archive_digest != archive.digest:
            transaction.on_commit(partial(SkillArchive.delete_unused, skill.archive_digest))
        skill.description = package.description
        skill.summary = package.summary
        skill.uploaded_by = self.user
        skill.uploaded_at = timezone.now()
        skill.archive_digest = archive.digest
        skill.size_bytes = package.zip_size_bytes
        skill.file_count = package.file_count
        try:
            with transaction.atomic():
                skill.save()
        except IntegrityError as err:
            raise SkillChangedError(package.name) from err
        transaction.on_commit(OldUpload(package.name).remove)
        return skill
