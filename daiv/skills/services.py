from __future__ import annotations

import asyncio
import fcntl
import hashlib
import io
import logging
import shutil
import tempfile
import time
import zipfile
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, NamedTuple

from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.db.utils import Error as DjangoDBError
from django.utils.translation import gettext

import yaml

from core.model_choice import EMPTY_CHOICE, parse_model_choice
from core.site_settings import site_settings
from skills.conf import settings
from skills.constants import (
    ALLOWED_SUFFIXES,
    BUILTIN_SKILLS_PATH,
    CODE_REVIEW_AGENTS_PATH,
    CODE_REVIEW_SKILL,
    FORBIDDEN_PATH_PARTS,
    FORBIDDEN_SUFFIXES,
    FRONTMATTER_RE,
    MAX_FILES,
    MAX_PATH_DEPTH,
    MAX_PER_FILE_BYTES,
    MAX_UNPACKED_BYTES,
    MAX_ZIP_BYTES,
    SKILL_NAME_RE,
    SKILLS_CACHE_PATH,
    SKILLS_PATH,
    TMP_DIR,
    TRASH_DIR,
    TRASH_TTL_SECONDS,
    TRASH_ZIPS_DIR,
    ZIPS_DIR,
)
from skills.models import GlobalSkill, SkillInvocation

if TYPE_CHECKING:
    from deepagents.middleware.skills import SkillMetadata, SkillsState
    from langchain.tools import ToolRuntime

    from core.model_choice import ModelChoice
    from core.site_settings import SiteSettings, SiteSnapshot

logger = logging.getLogger("daiv.skills")


def _log_rmtree_error(func, path, exc: BaseException) -> None:
    # shutil.rmtree onexc callback: log instead of raising so cleanup is best-effort but visible.
    # The "not present" case is normal (e.g. cache never populated) — don't warn on it.
    if isinstance(exc, FileNotFoundError):
        return
    logger.warning("rmtree failed in %s on %s", func.__name__, path, exc_info=exc)


class SkillValidationError(Exception):
    """Raised when an uploaded zip fails validation."""

    def __init__(self, reason: str, code: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code


class SkillStorageError(Exception):
    """Raised when storing or removing a skill on disk fails."""


class GlobalSkillDirs(NamedTuple):
    dirs: dict[str, Path]
    """The skills' directories by name, each holding a ``SKILL.md``."""
    errors: list[str]
    """What was left out and why, worded for the agent: no host paths."""


def _skill_dirs(root: Path) -> GlobalSkillDirs:
    """The skill directories directly under ``root``. Dot-prefixed directories hold the storage layer's own state
    (``.tmp``, ``.trash``, ``.zips``), and ``__pycache__`` is no skill. An unreadable ``root``, or a directory without
    a readable ``SKILL.md``, is logged, left out and reported in ``errors``."""
    try:
        entries = sorted(root.iterdir())
    except OSError as exc:
        logger.exception("Could not read global skills root '%s'; leaving its skills out", root)
        return GlobalSkillDirs({}, [f"Some global skills failed to load: {exc.strerror or type(exc).__name__}"])
    dirs: dict[str, Path] = {}
    errors: list[str] = []
    for entry in entries:
        if not entry.is_dir() or entry.name.startswith(".") or entry.name == "__pycache__":
            continue
        if (entry / "SKILL.md").is_file():
            dirs[entry.name] = entry
        else:
            logger.warning("Global skill directory '%s' has no readable SKILL.md; leaving it out", entry)
            errors.append(f"Cannot load skill '{entry.name}': no readable SKILL.md")
    return GlobalSkillDirs(dirs, errors)


def global_skill_dirs() -> GlobalSkillDirs:
    """The built-in skills and the custom ones under ``CUSTOM_SKILLS_PATH``, a custom skill shadowing the built-in of
    the same name; a custom root that doesn't exist yet just holds no skills."""
    builtin = _skill_dirs(BUILTIN_SKILLS_PATH)
    if settings.CUSTOM_SKILLS_PATH is None or not settings.CUSTOM_SKILLS_PATH.exists():
        return builtin
    custom = _skill_dirs(settings.CUSTOM_SKILLS_PATH)
    return GlobalSkillDirs({**builtin.dirs, **custom.dirs}, builtin.errors + custom.errors)


class GlobalSkillFiles(NamedTuple):
    dirs: dict[str, Path]
    """The skills' directories by their path relative to the skills root, parents before children."""
    files: dict[str, Path]
    """The skills' files by their path relative to the skills root (``<skill>/<path in the skill>``); ``__pycache__``
    and ``.pyc`` are left out."""
    errors: list[str]
    """What was left out and why, worded for the agent: no host paths."""

    def read(self, path: str) -> bytes | None:
        """The bytes of the file at ``path``; ``None`` when it can't be read, which is logged and reported in
        ``errors``: a skill's ``SKILL.md`` as ``Cannot load skill``, any other file as ``may be incomplete``."""
        source = self.files[path]
        try:
            return source.read_bytes()
        except OSError as exc:
            name = path.split("/", 1)[0]
            fatal = path == f"{name}/SKILL.md"
            _report_unreadable(name, exc, self.errors, fatal=fatal, failed_to=f"load '{source.name}'")
            return None


def global_skill_files() -> GlobalSkillFiles:
    """The directories and files of the global skills (:func:`global_skill_dirs`), hygiene noise such as
    ``__pycache__`` left out. A directory that can't be listed is logged, left out and reported in ``errors``: the
    skill's own as ``Cannot load skill``, one below it as ``may be incomplete``. ``read`` reads a file."""
    skill_dirs, errors = global_skill_dirs()
    found = GlobalSkillFiles({}, {}, errors)
    for name, skill_dir in skill_dirs.items():
        _walk_skill(name, skill_dir, found)
    return found


def _walk_skill(name: str, skill_dir: Path, found: GlobalSkillFiles) -> None:
    def on_error(exc: OSError) -> None:
        fatal = Path(exc.filename) == skill_dir
        _report_unreadable(name, exc, found.errors, fatal=fatal, failed_to="read a directory")

    for root, subdirs, filenames in skill_dir.walk(on_error=on_error):
        subdirs[:] = [subdir for subdir in subdirs if not _is_noise_part(subdir)]
        rel_root = Path(name) / root.relative_to(skill_dir)
        found.dirs[rel_root.as_posix()] = root
        for filename in filenames:
            if not _is_noise_part(filename):
                found.files[(rel_root / filename).as_posix()] = root / filename


def _report_unreadable(name: str, exc: OSError, errors: list[str], *, fatal: bool, failed_to: str) -> None:
    # ``exc.strerror`` omits the host path (it lives in ``exc.filename``), so the path stays in the log.
    logger.warning("Failed to read '%s' (skill='%s'), skipping", exc.filename, name)
    reason = exc.strerror or type(exc).__name__
    if fatal:
        errors.append(f"Cannot load skill '{name}': {reason}")
    else:
        errors.append(f"Skill '{name}' may be incomplete: failed to {failed_to} ({reason})")


def _is_noise_part(part: str) -> bool:
    """Whether a skill path segment is hygiene noise (``__pycache__``, ``.git``, bytecode), dropped silently."""
    _, dot, suffix = part.rpartition(".")
    return part in FORBIDDEN_PATH_PARTS or (bool(dot) and f".{suffix.lower()}" in FORBIDDEN_SUFFIXES)


def _skill_metadata(skill_dir: Path) -> SkillMetadata | None:
    """The metadata the agent loads ``skill_dir`` with; ``None``, logged, when it can't load it."""
    from deepagents.middleware.skills import _parse_skill_metadata

    skill_md = skill_dir / "SKILL.md"
    try:
        content = skill_md.read_text(encoding="utf-8")
    except OSError, UnicodeDecodeError:
        logger.warning("Failed to read SKILL.md at %s", skill_md, exc_info=True)
        return None
    return _parse_skill_metadata(content, str(skill_md), skill_dir.name)


BUILTIN_SKILL_DIRS: dict[str, Path] = _skill_dirs(BUILTIN_SKILLS_PATH).dirs
BUILTIN_SKILL_NAMES: frozenset[str] = frozenset(BUILTIN_SKILL_DIRS)


@lru_cache(maxsize=1)
def list_builtins() -> list[dict[str, str]]:
    """Return ``[{"name", "description"}, ...]`` for each skill shipped under
    ``BUILTIN_SKILLS_PATH``. Memoised — built-ins are fixed at deploy time."""
    return [
        {"name": name, "description": metadata["description"] if (metadata := _skill_metadata(path)) else ""}
        for name, path in _skill_dirs(BUILTIN_SKILLS_PATH).dirs.items()
    ]


def list_global_skills() -> dict[str, str]:
    """Return ``{name: description}`` for the global skills the agent loads (see :func:`global_skill_dirs`), keyed by
    the frontmatter ``name`` the agent invokes them by."""
    skills = {
        metadata["name"]: metadata["description"]
        for path in global_skill_dirs().dirs.values()
        if (metadata := _skill_metadata(path)) is not None
    }
    return dict(sorted(skills.items()))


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


def declared_skill_choice(root: Path) -> ModelChoice:
    """The model and thinking level the SKILL.md in ``root`` declares under ``metadata``; empty when none."""
    metadata = (_skill_metadata(root) or {}).get("metadata")
    if not isinstance(metadata, Mapping):
        return EMPTY_CHOICE
    return parse_model_choice(metadata, source=f"{root.name} SKILL.md", log_level=logging.WARNING)


def _global_skill_root(name: str) -> Path | None:
    """The directory of the global skill ``name``: the custom one, else the built-in; ``None`` when neither exists."""
    for base in (settings.CUSTOM_SKILLS_PATH, BUILTIN_SKILLS_PATH):
        if base is not None and (base / name / "SKILL.md").is_file():
            return base / name
    return None


def _declared_choice_of(name: str) -> ModelChoice:
    try:
        root = _global_skill_root(name)
        return declared_skill_choice(root) if root is not None else EMPTY_CHOICE
    except Exception:
        logger.warning("Could not read the declared model of skill '%s'", name, exc_info=True)
        return EMPTY_CHOICE


async def adeclared_skill_choice(name: str) -> ModelChoice:
    """The choice the skill ``name``'s SKILL.md declares: the custom global skill's, else the built-in's; empty when
    none or unreadable. The file reads run off the event loop."""
    return await asyncio.to_thread(_declared_choice_of, name)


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

    Constructed only by ``SkillPackage.inspect``. Holds the original zip bytes
    so the storage layer can write the ``.zips/<name>.zip`` sidecar without
    re-reading from the upload stream.
    """

    name: str
    description: str
    zip_bytes: bytes
    zip_size_bytes: int
    unpacked_size_bytes: int
    file_count: int
    checksum: str

    @classmethod
    def inspect(cls, stream: BinaryIO) -> SkillPackage:
        zip_bytes = stream.read()
        if len(zip_bytes) > MAX_ZIP_BYTES:
            raise SkillValidationError(
                gettext("zip exceeds maximum size of %(max)d bytes") % {"max": MAX_ZIP_BYTES}, code="zip_too_large"
            )
        checksum = hashlib.sha256(zip_bytes).hexdigest()

        try:
            zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
        except zipfile.BadZipFile as err:
            raise SkillValidationError(gettext("not a valid zip archive"), code="bad_zip") from err

        with zf:
            # __pycache__/*.pyc and similar hygiene noise routinely sneak into
            # uploaded zips. Drop them silently rather than refusing the whole
            # upload — they're not a security risk, the user almost always
            # wants the rest of the zip, and the agent never reads bytecode.
            infos = [i for i in zf.infolist() if not i.is_dir() and not cls._is_noise(i)]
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

            skill_md_path = f"{top_level}/SKILL.md"
            try:
                skill_md_bytes = zf.read(skill_md_path)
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
                zip_bytes=zip_bytes,
                zip_size_bytes=len(zip_bytes),
                unpacked_size_bytes=total,
                file_count=len(infos),
                checksum=checksum,
            )

    @staticmethod
    def _is_noise(info: zipfile.ZipInfo) -> bool:
        """Hygiene-only filter for entries we drop silently (vs reject)."""
        return any(_is_noise_part(part) for part in info.filename.split("/"))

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


async def _classify_source(name: str, skill_path: str) -> SkillInvocation.Source:
    """Classify a skill invocation by name + virtual path.

    A custom global skill shadows a built-in of the same name, so a
    ``GlobalSkill`` row wins over ``BUILTIN_SKILL_NAMES`` membership when both
    match. Anything outside ``SKILLS_PATH`` is treated as per-repo; if
    a new skill location is introduced and not added here, the caller logs a
    warning.
    """
    if skill_path.startswith(SKILLS_PATH + "/"):
        if await GlobalSkill.objects.filter(name=name).aexists():
            return SkillInvocation.Source.GLOBAL
        if name in BUILTIN_SKILL_NAMES:
            return SkillInvocation.Source.BUILTIN
    return SkillInvocation.Source.REPO


async def record_invocation(
    name: str, skill_path: str, runtime: ToolRuntime[Any, SkillsState], *, source: SkillInvocation.Source | None = None
) -> None:
    """Persist a SkillInvocation row, classified by ``skill_path`` unless the caller knows the ``source``.

    Telemetry failure must never abort a skill invocation, so DB and
    validation errors are logged and discarded. Invariant violations
    (missing thread_id or repository context) are logged separately — they
    indicate an architectural bug, not a transient telemetry hiccup, but
    they still cannot be allowed to block the agent.
    """
    try:
        if source is None:
            source = await _classify_source(name, skill_path)
            # A repo-classified path that doesn't look like a per-repo .agents/skills
            # layout means a new skill location appeared and _classify_source needs
            # updating — surface it instead of silently lumping it into REPO.
            if source is SkillInvocation.Source.REPO and "/.agents/skills/" not in skill_path:
                logger.warning("unclassified skill path %r for skill %r", skill_path, name)
        try:
            thread_id = runtime.config["configurable"]["thread_id"]
            repo_slug = runtime.context.repository.slug
        except KeyError, AttributeError, TypeError:
            # TypeError covers the case where runtime.config or its
            # "configurable" entry is None (subscripting None raises TypeError,
            # not KeyError). All three are invariant violations rather than
            # transient telemetry failures, but the docstring guarantee that
            # recording cannot abort the agent still applies.
            logger.exception("Failed to record skill invocation for %r: missing thread_id or repository context", name)
            return
        await SkillInvocation.objects.acreate(name=name, source=source, repo_slug=repo_slug, thread_id=thread_id)
    except DjangoDBError, ValidationError:
        # ``DjangoDBError`` is the common base of ``DatabaseError`` and
        # ``InterfaceError`` — needed because ``_classify_source`` hits the DB,
        # so a broken connection can surface here too.
        logger.exception("Failed to record skill invocation for %r", name)


class SkillStorage:
    """Owns the on-disk layout under ``CUSTOM_SKILLS_PATH`` and the DB row for
    each global skill. The agent's skills middleware reads from ``self.root``
    directly; this class is the only thing that writes to it."""

    def __init__(self) -> None:
        if settings.CUSTOM_SKILLS_PATH is None:
            raise SkillStorageError("CUSTOM_SKILLS_PATH is not configured")
        self.root: Path = Path(settings.CUSTOM_SKILLS_PATH)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / TMP_DIR).mkdir(exist_ok=True)
        (self.root / TRASH_DIR).mkdir(exist_ok=True)
        (self.root / TRASH_ZIPS_DIR).mkdir(parents=True, exist_ok=True)
        (self.root / ZIPS_DIR).mkdir(exist_ok=True)

    @contextmanager
    def _lock(self, name: str):
        # Per-skill exclusive lock under .tmp so concurrent replace/delete for the
        # same name can't race on the FS swap. flock is released when the fd
        # closes; the .lock file itself can persist (zero-byte).
        lock_path = self.root / TMP_DIR / f"{name}.lock"
        with lock_path.open("a") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)

    def replace(self, pkg: SkillPackage, *, uploaded_by) -> GlobalSkill:
        staged = self._stage_extract(pkg)
        try:
            with self._lock(pkg.name):
                try:
                    trashed_tree, trashed_zip = self._swap_in(pkg, staged)
                    try:
                        with transaction.atomic():
                            skill, _created = GlobalSkill.objects.update_or_create(
                                name=pkg.name,
                                defaults={
                                    "description": pkg.description,
                                    "uploaded_by": uploaded_by,
                                    "size_bytes": pkg.unpacked_size_bytes,
                                    "file_count": pkg.file_count,
                                    "checksum": pkg.checksum,
                                },
                            )
                    except DatabaseError, OSError:
                        logger.exception("DB swap failed for skill %r; rolling back filesystem", pkg.name)
                        self._rollback_swap(pkg, trashed_tree, trashed_zip)
                        raise
                finally:
                    # Cache + trash housekeeping must run under the same lock as the swap so a
                    # concurrent replace/delete can't observe a stale cache for this name.
                    self._invalidate_cache(pkg.name)
                    self.sweep_trash()
        finally:
            shutil.rmtree(staged, ignore_errors=True)
        return skill

    def delete(self, name: str) -> None:
        with self._lock(name):
            old_tree = self.root / name
            old_zip = self.root / ZIPS_DIR / f"{name}.zip"
            ts = str(time.time_ns())
            trashed_tree = self.root / TRASH_DIR / f"{name}.{ts}"
            trashed_zip = self.root / TRASH_ZIPS_DIR / f"{name}.{ts}.zip"

            moved_tree = False
            moved_zip = False
            if old_tree.exists():
                old_tree.replace(trashed_tree)
                moved_tree = True
            if old_zip.exists():
                old_zip.replace(trashed_zip)
                moved_zip = True

            try:
                with transaction.atomic():
                    GlobalSkill.objects.filter(name=name).delete()
            except DatabaseError, OSError:
                logger.exception("DB delete failed for skill %r; restoring filesystem", name)
                if moved_tree and trashed_tree.exists():
                    try:
                        trashed_tree.replace(old_tree)
                    except OSError:
                        logger.exception("Failed to restore old tree during delete rollback for %r", name)
                if moved_zip and trashed_zip.exists():
                    try:
                        trashed_zip.replace(old_zip)
                    except OSError:
                        logger.exception("Failed to restore old zip during delete rollback for %r", name)
                raise
            finally:
                self._invalidate_cache(name)
                self.sweep_trash()

    def _stage_extract(self, pkg: SkillPackage) -> Path:
        staged_parent = self.root / TMP_DIR
        staged = Path(tempfile.mkdtemp(prefix=f"{pkg.name}.", dir=staged_parent))
        with zipfile.ZipFile(io.BytesIO(pkg.zip_bytes)) as zf:
            for info in zf.infolist():
                # Mirror ``SkillPackage.inspect``'s noise filter so dropped
                # entries never land on disk even though they ride along in
                # the stored zip.
                if info.is_dir() or SkillPackage._is_noise(info):
                    continue
                target = staged / info.filename
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, Path(target).open("wb") as dst:
                    shutil.copyfileobj(src, dst)
        return staged

    def _swap_in(self, pkg: SkillPackage, staged: Path) -> tuple[Path | None, Path | None]:
        new_tree = self.root / pkg.name
        staged_tree = staged / pkg.name
        if not staged_tree.is_dir():
            raise SkillStorageError(
                gettext("staged extraction did not produce '%(name)s/' top-level dir") % {"name": pkg.name}
            )

        ts = str(time.time_ns())
        old_tree_target = self.root / TRASH_DIR / f"{pkg.name}.{ts}"
        old_zip_target = self.root / TRASH_ZIPS_DIR / f"{pkg.name}.{ts}.zip"
        old_zip = self.root / ZIPS_DIR / f"{pkg.name}.zip"

        trashed_tree: Path | None = None
        trashed_zip: Path | None = None
        if new_tree.exists():
            new_tree.replace(old_tree_target)
            trashed_tree = old_tree_target
        if old_zip.exists():
            old_zip.replace(old_zip_target)
            trashed_zip = old_zip_target

        try:
            staged_tree.replace(new_tree)
            tmp_zip = self.root / ZIPS_DIR / f"{pkg.name}.zip.tmp"
            tmp_zip.write_bytes(pkg.zip_bytes)
            tmp_zip.replace(self.root / ZIPS_DIR / f"{pkg.name}.zip")
        except OSError:
            self._rollback_swap(pkg, trashed_tree, trashed_zip)
            raise

        return trashed_tree, trashed_zip

    def _rollback_swap(self, pkg: SkillPackage, trashed_tree: Path | None, trashed_zip: Path | None) -> None:
        new_tree = self.root / pkg.name
        new_zip = self.root / ZIPS_DIR / f"{pkg.name}.zip"
        # Move the new tree (if any) aside so we can restore old.
        if new_tree.exists():
            quarantine = self.root / TMP_DIR / f"{pkg.name}.failed.{time.time_ns()}"
            try:
                new_tree.replace(quarantine)
            except OSError:
                logger.exception("Failed to quarantine new tree during rollback for %r", pkg.name)
        if new_zip.exists():
            try:
                new_zip.unlink()
            except OSError:
                logger.exception("Failed to remove new zip during rollback for %r", pkg.name)
        if trashed_tree is not None and trashed_tree.exists():
            try:
                trashed_tree.replace(new_tree)
            except OSError:
                logger.exception("Failed to restore old tree during rollback for %r", pkg.name)
        if trashed_zip is not None and trashed_zip.exists():
            try:
                trashed_zip.replace(new_zip)
            except OSError:
                logger.exception("Failed to restore old zip during rollback for %r", pkg.name)

    def sweep_trash(self) -> None:
        """Remove .trash entries older than ``TRASH_TTL_SECONDS``."""
        cutoff = time.time() - TRASH_TTL_SECONDS
        for parent in (self.root / TRASH_DIR, self.root / TRASH_ZIPS_DIR):
            if not parent.is_dir():
                continue
            for entry in parent.iterdir():
                # Skip dotfiles (e.g. the nested .zips dir under .trash) — they belong to the storage layer.
                if entry.name.startswith("."):
                    continue
                try:
                    mtime = entry.stat().st_mtime
                except FileNotFoundError:
                    continue
                if mtime < cutoff:
                    if entry.is_dir():
                        shutil.rmtree(entry, onexc=_log_rmtree_error)
                    else:
                        try:
                            entry.unlink()
                        except OSError:
                            logger.exception("Failed to sweep trash entry: %s", entry)

    def _invalidate_cache(self, name: str) -> None:
        # Drop the per-skill cache dir so the next turn re-uploads.
        shutil.rmtree(SKILLS_CACHE_PATH / name, onexc=_log_rmtree_error)
