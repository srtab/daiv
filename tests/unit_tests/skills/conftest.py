from __future__ import annotations

import io
import zipfile
from typing import TYPE_CHECKING

from django.core.files.storage import InMemoryStorage, default_storage

import pytest
from skills.constants import MAX_PERSONAL_SKILLS
from skills.services import SkillPackage, SkillService
from skills.storage import SkillArchive

from accounts.models import User

if TYPE_CHECKING:
    from collections.abc import Callable

    from skills.models import Skill


@pytest.fixture(autouse=True)
def media(monkeypatch):
    """An empty media storage."""
    default_storage.exists("")
    monkeypatch.setattr(default_storage, "_wrapped", InMemoryStorage())
    return default_storage


@pytest.fixture
def upload(admin_user, skill_roots, build_skill_zip) -> Callable[..., Skill]:
    """Return a helper that uploads a skill, over the one of its name: as an admin for everyone, or as ``owner`` for
    themselves. No other skill exists."""

    def _upload(skill_name: str = "demo", *, owner=None, **zip_options) -> Skill:
        from skills.models import Skill, SkillScope

        content = build_skill_zip(skill_name=skill_name, **zip_options)
        user, scope = (admin_user, SkillScope.GLOBAL) if owner is None else (owner, SkillScope.USER)
        current = Skill.objects.of_owner(user, scope).filter(name=skill_name).first()
        return SkillService(user).upload(
            SkillPackage.inspect(io.BytesIO(content)), scope=scope, replaces=current.version if current else None
        )

    return _upload


@pytest.fixture
def personal(upload, member_user) -> Skill:
    """The skill "private" of a member with a name."""
    member_user.name = "Marta Silva"
    member_user.save()
    return upload("private", owner=member_user)


@pytest.fixture
def fill_skills(db) -> Callable[..., None]:
    """Return a helper that gives a person as many skills of their own as one can have: ``own-0`` and on."""

    def _fill(owner: User, *, size_bytes: int = 1) -> None:
        from skills.models import Skill, SkillScope

        Skill.objects.bulk_create(
            Skill(name=f"own-{n}", scope=SkillScope.USER, user=owner, size_bytes=size_bytes, file_count=1)
            for n in range(MAX_PERSONAL_SKILLS)
        )

    return _fill


@pytest.fixture
def other_user(db) -> User:
    """A second member."""
    return User.objects.create_user("other", "other@x.test", "x")


@pytest.fixture
def lose_files(media):
    """Return a helper that drops an upload's ZIP from the media volume."""
    return lambda skill: media.delete(SkillArchive.key(skill.archive_digest))


@pytest.fixture
def build_skill_zip() -> Callable[..., bytes]:
    """Return a helper that builds a skill zip in-memory.

    Default produces a valid zip:
        <skill_name>/SKILL.md

    ``top_level_overrides`` lets a test produce a zip with multiple top-level
    directories. ``omit_skill_md`` skips writing SKILL.md (for testing the
    missing-manifest path). ``extra_files`` adds files under the top-level dir.
    ``metadata`` goes under that key of the frontmatter.
    """

    def _build(
        *,
        skill_name: str = "demo",
        description: str = "A demo skill",
        skill_md_extra_body: str = "Body content here.",
        extra_files: dict[str, bytes] | None = None,
        omit_skill_md: bool = False,
        top_level_overrides: list[str] | None = None,
        metadata: dict[str, str] | None = None,
    ) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            # A fixed date: two builds of one skill are then the same bytes, whatever the clock did in between.
            def write(name: str, data: bytes) -> None:
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(info, data)

            names = top_level_overrides or [skill_name]
            for name in names:
                if not omit_skill_md:
                    extra = "".join(f"\n  {key}: {value}" for key, value in (metadata or {}).items())
                    frontmatter = f"name: {name}\ndescription: {description}" + (extra and f"\nmetadata:{extra}")
                    skill_md = f"---\n{frontmatter}\n---\n\n{skill_md_extra_body}\n"
                    write(f"{name}/SKILL.md", skill_md.encode("utf-8"))
                for rel, data in (extra_files or {}).items():
                    write(f"{name}/{rel}", data)
        return buf.getvalue()

    return _build
