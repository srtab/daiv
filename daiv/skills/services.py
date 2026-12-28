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
from django.utils.html import format_html
from django.utils.translation import gettext

import yaml
from yaml.reader import ReaderError

from accounts.models import User
from core.model_choice import EMPTY_CHOICE, parse_model_choice
from core.models import LoadStatus
from core.site_settings import site_settings
from skills.constants import (
    ALLOWED_SUFFIXES,
    CODE_REVIEW_AGENTS_PATH,
    CODE_REVIEW_SKILL,
    FRONTMATTER_RE,
    MAX_FILES,
    MAX_PATH_DEPTH,
    MAX_PATH_SEGMENT_BYTES,
    MAX_PER_FILE_BYTES,
    MAX_PERSONAL_SKILLS,
    MAX_PERSONAL_ZIPS_BYTES,
    MAX_UNPACKED_BYTES,
    MAX_ZIP_BYTES,
    PLAN_SKILL,
    SKILL_NAME_RE,
)
from skills.files import SKILL_MD, SkillDocument, SkillFile
from skills.models import DisabledBuiltinSkill, Skill, SkillInvocation, SkillScope
from skills.storage import OldUpload, SkillArchive

if TYPE_CHECKING:
    from deepagents.middleware.skills import SkillsState
    from langchain.tools import ToolRuntime

    from core.model_choice import ModelChoice
    from core.site_settings import SiteSettings, SiteSnapshot
    from skills.catalog import CatalogSkill
    from skills.models import SkillVersion

logger = logging.getLogger("daiv.skills")

ENCRYPTED_FLAG = 0x1
# ``zipfile`` bounds what one read unpacks for these alone: a tiny bzip2 or LZMA member can fill the memory.
READABLE_COMPRESSION = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})


class FrontmatterLoader(yaml.SafeLoader):
    """``SafeLoader`` without aliases: a few nested ones make a value whose text fills the memory."""

    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):
            raise yaml.MarkedYAMLError(problem="aliases are refused", problem_mark=self.peek_event().start_mark)
        return super().compose_node(parent, index)


class SkillValidationError(Exception):
    """An uploaded ZIP is refused. ``reason`` is HTML for whoever uploaded it.

    Args:
        text: The reason, trusted HTML with ``{placeholders}``.
        code: Which requirement it breaks.
        names: What fills the placeholders, set as code; it comes from the ZIP, so it is escaped.
    """

    def __init__(self, text: str, code: str, **names: str) -> None:
        # ``code`` is never a placeholder: ``format_html`` refuses a call without arguments.
        reason = format_html(
            text, code=code, **{key: format_html("<code>{}</code>", name) for key, name in names.items()}
        )
        super().__init__(reason)
        self.reason = reason
        self.code = code


class SkillChangedError(Exception):
    """The skill that now has the name isn't the one the upload was meant to replace; nothing was stored."""


class SkillLimitError(Exception):
    """The upload would take a person's own skills over a limit; nothing was stored. ``reason`` is for that person."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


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
        """The skill in ``stream``, a ZIP. Raises :class:`SkillValidationError` for the first requirement it breaks."""
        zip_bytes = stream.read(MAX_ZIP_BYTES + 1)
        if len(zip_bytes) > MAX_ZIP_BYTES:
            raise SkillValidationError(
                gettext("The ZIP is over 5 MB, the most a skill can hold."), code="zip_too_large"
            )

        try:
            zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
        # A crafted file makes ``zipfile`` raise more than ``BadZipFile``.
        except Exception as err:
            logger.warning("Refused a skill ZIP that can't be opened", exc_info=True)
            raise cls._damaged("bad_zip") from err

        with zf:
            entries = zf.infolist()
            if any(info.flag_bits & ENCRYPTED_FLAG for info in entries):
                raise SkillValidationError(
                    gettext("The ZIP has a password. Zip the folder again without one."), code="encrypted"
                )
            # __pycache__/*.pyc and similar hygiene noise routinely sneak into
            # uploaded zips. Drop them silently rather than refusing the whole
            # upload — they're not a security risk, the user almost always
            # wants the rest of the zip, and the agent never reads bytecode.
            infos = [i for i in entries if not i.is_dir() and not SkillFile.is_noise(i.filename)]
            if len(infos) > MAX_FILES:
                raise SkillValidationError(
                    gettext("The ZIP has over 200 files, the most a skill can hold."), code="too_many_files"
                )

            total = 0
            for info in infos:
                cls._check_entry(info)
                total += info.file_size
                if total > MAX_UNPACKED_BYTES:
                    raise SkillValidationError(
                        gettext("The files take over 25 MB once unpacked, the most a skill can hold."),
                        code="unpacked_too_large",
                    )

            top_level = cls._single_top_level(infos)
            if not SKILL_NAME_RE.match(top_level):
                raise SkillValidationError(
                    gettext(
                        "{folder} can’t be a skill’s name. Use up to 63 lowercase letters, digits and hyphens, and "
                        "don’t start with a hyphen."
                    ),
                    code="bad_skill_name",
                    folder=top_level,
                )
            cls._check_unpacks(zf, infos)

            skill_md_path = f"{top_level}/{SKILL_MD}"
            try:
                skill_md_bytes = SkillArchive.read_member(zf, zf.getinfo(skill_md_path))
            except KeyError as err:
                raise SkillValidationError(
                    gettext("{path} is missing. Every skill needs one."), code="missing_skill_md", path=skill_md_path
                ) from err

            try:
                skill_md_text = skill_md_bytes.decode("utf-8")
            except UnicodeDecodeError as err:
                raise SkillValidationError(
                    gettext("{path} isn’t saved as UTF-8 text."), code="bad_skill_md_encoding", path=skill_md_path
                ) from err
            frontmatter = cls._parse_frontmatter(skill_md_text)
            description = cls._require_frontmatter_fields(frontmatter, top_level)

            return cls(
                name=top_level,
                description=cls._storable(description),
                summary=cls._storable(SkillDocument(skill_md_text, name=top_level).summary),
                zip_bytes=zip_bytes,
                zip_size_bytes=len(zip_bytes),
                file_count=len(infos),
            )

    @staticmethod
    def _storable(text: str) -> str:
        """``text`` without what a YAML escape can write and the database can't hold: a NUL, half a surrogate pair."""
        return text.encode("utf-8", "ignore").decode("utf-8").replace("\x00", "")

    @staticmethod
    def _damaged(code: str) -> SkillValidationError:
        return SkillValidationError(gettext("This isn’t a ZIP file, or it’s damaged."), code=code)

    @staticmethod
    def _check_entry(info: zipfile.ZipInfo) -> None:
        name = info.filename
        outside = gettext("{path} is a link or points outside the folder. Remove it and zip the folder again.")
        # Symlink check on unix-mode bits in external_attr (high 16 bits)
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise SkillValidationError(outside, code="symlink", path=name)

        parts = name.split("/")
        if name.startswith("/") or (len(name) >= 2 and name[1] == ":") or ".." in parts:
            raise SkillValidationError(outside, code="unsafe_path", path=name)

        for part in parts:
            if len(part.encode()) > MAX_PATH_SEGMENT_BYTES:
                raise SkillValidationError(
                    gettext("{path} has a name that’s too long. Shorten it and zip the folder again."),
                    code="path_segment_too_long",
                    path=name,
                )
            if part.startswith("."):
                raise SkillValidationError(
                    gettext("{path} is hidden. Remove it and zip the folder again."), code="hidden_path_part", path=name
                )

        leaf = parts[-1]
        suffix = ""
        if "." in leaf:
            suffix = "." + leaf.rsplit(".", 1)[1].lower()

        if suffix not in ALLOWED_SUFFIXES:
            raise SkillValidationError(
                gettext("{path} isn’t a file type a skill can hold. Remove it and zip the folder again."),
                code="disallowed_suffix",
                path=name,
            )

        # Depth = number of "/" in the path. "demo/foo.md" has depth 1.
        if name.count("/") > MAX_PATH_DEPTH:
            raise SkillValidationError(gettext("{path} is more than 8 folders deep."), code="path_too_deep", path=name)

        if info.file_size > MAX_PER_FILE_BYTES:
            raise SkillValidationError(
                gettext("{path} is over 1 MB, the most one file can be."), code="per_file_too_large", path=name
            )

        if info.compress_type not in READABLE_COMPRESSION:
            raise SkillValidationError(
                gettext("{path} is compressed in a way DAIV can’t read. Zip the folder again."),
                code="unsupported_compression",
                path=name,
            )

    @classmethod
    def _check_unpacks(cls, zf: zipfile.ZipFile, infos: list[zipfile.ZipInfo]) -> None:
        """Refuse what a run could not unpack, since the ZIP is stored without unpacking it."""
        directories = {parent for info in infos for parent in PurePosixPath(info.filename).parents}
        for info in infos:
            if PurePosixPath(info.filename) in directories:
                raise cls._damaged("path_conflict")
            try:
                SkillArchive.read_member(zf, info)
            # Each kind of damage raises its own unrelated type.
            except Exception as err:
                logger.warning("Refused a skill ZIP over %r, which can't be unpacked", info.filename, exc_info=True)
                raise cls._damaged("unreadable_file") from err

    @staticmethod
    def _single_top_level(infos: list[zipfile.ZipInfo]) -> str:
        folders = {info.filename.partition("/")[0] for info in infos if "/" in info.filename}
        if len(folders) != 1 or any("/" not in info.filename for info in infos):
            raise SkillValidationError(
                gettext("Put the skill in one folder, then zip that folder."), code="not_one_folder"
            )
        return folders.pop()

    @classmethod
    def _parse_frontmatter(cls, content: str) -> dict:
        match = FRONTMATTER_RE.match(content)
        if not match:
            raise cls._bad_frontmatter("missing_frontmatter")
        try:
            data = yaml.load(match.group(1), Loader=FrontmatterLoader)  # noqa: S506
        # A value PyYAML can't convert raises more than ``YAMLError``: ``ValueError``, ``KeyError``, ``AttributeError``.
        except Exception as err:
            line = cls._yaml_error_line(err, match.group(1))
            # The line counts from the top of the file, not of the block.
            offset = content[: match.start(1)].count("\n")
            raise cls._bad_frontmatter("bad_frontmatter_yaml", None if line is None else offset + line) from err
        if not isinstance(data, dict):
            raise cls._bad_frontmatter("bad_frontmatter_type")
        return data

    @staticmethod
    def _yaml_error_line(err: Exception, block: str) -> int | None:
        """The line of ``block`` at fault, from 1; ``None`` when PyYAML doesn't say."""
        if isinstance(err, yaml.MarkedYAMLError) and err.problem_mark is not None:
            return err.problem_mark.line + 1
        if isinstance(err, ReaderError):
            return block[: err.position].count("\n") + 1
        return None

    @staticmethod
    def _bad_frontmatter(code: str, line: int | None = None) -> SkillValidationError:
        text = gettext(
            "SKILL.md must start with a block between two <code>---</code> lines that sets <code>name</code> and "
            "<code>description</code>."
        )
        if line is None:
            return SkillValidationError(text, code=code)
        at_fault = gettext("Line {line} isn’t valid.")
        return SkillValidationError(f"{text} {at_fault}", code=code, line=str(line))

    @staticmethod
    def _require_frontmatter_fields(data: dict, top_level: str) -> str:
        """Check the name and the description, and return the description."""
        raw_name = data.get("name")
        raw_description = data.get("description")
        name = "" if raw_name is None else str(raw_name).strip()
        description = "" if raw_description is None else str(raw_description).strip()
        if not name:
            raise SkillValidationError(gettext("SKILL.md doesn’t set a <code>name</code>."), code="missing_name")
        if name != top_level:
            raise SkillValidationError(
                gettext("The folder is {folder}, but SKILL.md says {name}. Make them the same."),
                code="name_mismatch",
                folder=top_level,
                name=name,
            )
        if not description:
            raise SkillValidationError(
                gettext(
                    "SKILL.md doesn’t set a <code>description</code>. The agent needs it to know when to use the skill."
                ),
                code="missing_description",
            )
        if len(description) > 1024:
            raise SkillValidationError(
                gettext("The description is over 1,024 characters. Shorten it."), code="description_too_long"
            )
        return description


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
        skill = context.skills.placed(name, skill_path)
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


class AlwaysOnError(ValueError):
    """The built-in skill can't be disabled."""


class SkillService:
    """What ``user`` may do to stored skills; nothing else writes their rows and ZIPs.

    Raises :class:`PermissionDenied` when they may not.
    """

    def __init__(self, user: User) -> None:
        self.user = user

    @property
    def scopes(self) -> tuple[SkillScope, ...]:
        """Whom ``user`` may upload for: themselves; an admin, everyone too."""
        return (SkillScope.USER, SkillScope.GLOBAL) if self.user.is_admin else (SkillScope.USER,)

    def require_scope(self, scope: SkillScope) -> None:
        """Refuse a skill for everyone to anyone but an admin."""
        if scope not in self.scopes:
            raise PermissionDenied("Only an admin can change the skills for everyone")

    def check_limits(self, package: SkillPackage) -> None:
        """Raise :class:`SkillLimitError` when ``package``, as the person's own skill, would pass one of the limits on
        them. It counts in place of the one it replaces."""
        sizes = dict(Skill.objects.of_owner(self.user, SkillScope.USER).values_list("name", "size_bytes"))
        if package.name not in sizes and len(sizes) >= MAX_PERSONAL_SKILLS:
            raise SkillLimitError(
                gettext(
                    "You have 50 skills, the most one person can have. Delete one first, or replace one by uploading a "
                    "ZIP with its name."
                )
            )
        if sum((sizes | {package.name: package.zip_size_bytes}).values()) > MAX_PERSONAL_ZIPS_BYTES:
            raise SkillLimitError(
                gettext(
                    "With this ZIP, your skills would take over 50 MB in total, the most one person can have. Delete "
                    "one first, or make this ZIP smaller."
                )
            )

    def upload(self, package: SkillPackage, *, scope: SkillScope, replaces: SkillVersion | None) -> Skill:
        """Store ``package`` as the skill of its name of ``scope``'s owner, in place of ``replaces``, the version the
        person saw, or ``None`` when they saw none.

        Raises :class:`SkillChangedError` when another one has the name by now, and :class:`SkillLimitError` when the
        person has no room for it.
        """
        self.require_scope(scope)
        if replaces is not None:
            seen = Skill.objects.visible_to(self.user).filter(pk=replaces.skill_id).first()
            if seen is not None and not seen.is_owned_by(self.user):
                raise PermissionDenied("Only the skill's owner can replace it")
        archive = SkillArchive(package.zip_bytes)
        try:
            with transaction.atomic():
                skill = self._write(package, archive, scope, replaces)
        except Exception:
            SkillArchive.delete_unused(archive.digest)
            raise
        return skill

    def set_status(self, skill: Skill, status: LoadStatus) -> None:
        """Make ``skill`` Active or Disabled from the next run on."""
        if not skill.is_owned_by(self.user):
            raise PermissionDenied("Only the skill's owner can change its status")
        # Only the status: a replacement made meanwhile keeps its files.
        if not Skill.objects.filter(pk=skill.pk).update(status=status, modified=timezone.now()):
            raise Skill.DoesNotExist

    def set_builtin_status(self, name: str, status: LoadStatus) -> None:
        """Make the built-in skill ``name`` Active or Disabled for everyone from the next run on.

        Raises :class:`AlwaysOnError` for the one that can't be disabled.
        """
        self.require_scope(SkillScope.GLOBAL)
        if status == LoadStatus.ACTIVE:
            DisabledBuiltinSkill.objects.filter(name=name).delete()
        elif name == PLAN_SKILL:
            raise AlwaysOnError(name)
        else:
            DisabledBuiltinSkill.objects.get_or_create(name=name, defaults={"disabled_by": self.user})

    def delete(self, skill: Skill) -> None:
        """Delete ``skill``, and its ZIP once no other row holds it."""
        if not skill.is_owned_by(self.user):
            raise PermissionDenied("Only the skill's owner can delete it")
        with transaction.atomic():
            # Read again: a replacement since ``skill`` was loaded has another ZIP.
            stored = Skill.objects.select_for_update().filter(pk=skill.pk).first()
            if stored is not None:
                stored.delete()
            self._remove_old_upload(skill)

    def _write(
        self, package: SkillPackage, archive: SkillArchive, scope: SkillScope, replaces: SkillVersion | None
    ) -> Skill:
        is_personal = scope == SkillScope.USER
        if is_personal:
            # Two uploads at once would each see room for one more.
            User.objects.select_for_update(no_key=True).get(pk=self.user.pk)
        skill = Skill.objects.of_owner(self.user, scope).select_for_update().filter(name=package.name).first()
        if (skill.version if skill is not None else None) != replaces:
            raise SkillChangedError(package.name)
        if is_personal:
            self.check_limits(package)
        archive.store()
        if skill is None:
            skill = Skill(name=package.name, scope=scope, user=self.user if is_personal else None)
        elif skill.archive_digest and skill.archive_digest != archive.digest:
            transaction.on_commit(partial(SkillArchive.delete_unused, skill.archive_digest))
        skill.description = package.description
        skill.summary = package.summary
        skill.uploaded_by = None if is_personal else self.user
        skill.uploaded_at = timezone.now()
        skill.archive_digest = archive.digest
        skill.size_bytes = package.zip_size_bytes
        skill.file_count = package.file_count
        try:
            with transaction.atomic():
                skill.save()
        except IntegrityError as err:
            raise SkillChangedError(package.name) from err
        self._remove_old_upload(skill)
        return skill

    @staticmethod
    def _remove_old_upload(skill: Skill) -> None:
        """On commit. Only skills for everyone were ever uploaded to the mounted folder."""
        if skill.scope == SkillScope.GLOBAL:
            transaction.on_commit(OldUpload(skill.name).remove)
