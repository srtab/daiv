from __future__ import annotations

import io
import zipfile
from typing import TYPE_CHECKING

from django.core.files.storage import InMemoryStorage, default_storage

import pytest
from skills.services import SkillPackage, SkillService
from skills.storage import SkillArchive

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
    """Return a helper that uploads a skill as an admin, over the one of its name; no other skill exists."""

    def _upload(skill_name: str = "demo", **zip_options) -> Skill:
        from skills.models import Skill

        content = build_skill_zip(skill_name=skill_name, **zip_options)
        current = Skill.objects.shared().filter(name=skill_name).first()
        return SkillService(admin_user).upload(
            SkillPackage.inspect(io.BytesIO(content)), replaces=current.version if current else None
        )

    return _upload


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
            names = top_level_overrides or [skill_name]
            for name in names:
                if not omit_skill_md:
                    extra = "".join(f"\n  {key}: {value}" for key, value in (metadata or {}).items())
                    frontmatter = f"name: {name}\ndescription: {description}" + (extra and f"\nmetadata:{extra}")
                    skill_md = f"---\n{frontmatter}\n---\n\n{skill_md_extra_body}\n"
                    zf.writestr(f"{name}/SKILL.md", skill_md.encode("utf-8"))
                for rel, data in (extra_files or {}).items():
                    zf.writestr(f"{name}/{rel}", data)
        return buf.getvalue()

    return _build
