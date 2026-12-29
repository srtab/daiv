import hashlib
import io
import logging
import os
import re
import zipfile
from pathlib import Path

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import migrations
from django.db.models import F

import yaml

logger = logging.getLogger("daiv.skills")

FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
NOISE_PARTS = {"__pycache__", ".git", ".gitignore"}
NOISE_SUFFIX = ".pyc"


def _uploads_folder():
    value = os.environ.get("DAIV_AGENT_CUSTOM_SKILLS_PATH")
    if value is None:
        return Path.home() / "data" / "skills"
    return None if value == "None" else Path(value)


def _is_whole(content, name):
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            return archive.testzip() is None and f"{name}/SKILL.md" in archive.namelist()
    except Exception:
        return False


def _zip_folder(folder):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(folder.rglob("*")):
            parts = path.relative_to(folder).parts
            if path.is_symlink() or not path.is_file():
                continue
            if NOISE_PARTS.intersection(parts) or path.name.lower().endswith(NOISE_SUFFIX):
                continue
            # A fixed date: zipfile refuses files dated before 1980.
            info = zipfile.ZipInfo("/".join((folder.name, *parts)))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, path.read_bytes())
    return buffer.getvalue()


def _read_upload(root, name):
    """The upload's ZIP, made again from its folder when there is no whole one; ``None`` when neither is there."""
    if root is None:
        return None
    zip_path = root / ".zips" / f"{name}.zip"
    try:
        if zip_path.is_file() and _is_whole(content := zip_path.read_bytes(), name):
            return content
        if not (root / name / "SKILL.md").is_file():
            return None
        content = _zip_folder(root / name)
    except OSError:
        logger.exception("Could not read the files of skill '%s'", name)
        return None
    try:
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        zip_path.write_bytes(content)
    except OSError:
        logger.exception("Could not write '%s': the folder beside it loads as a mounted skill", zip_path)
    return content


def _summary(content, name):
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            text = archive.read(f"{name}/SKILL.md").decode("utf-8")
        frontmatter = FRONTMATTER_RE.match(text)
        metadata = yaml.safe_load(frontmatter.group(1)).get("metadata") if frontmatter else None
        return str((metadata or {}).get("summary") or "").strip()
    except Exception:
        return ""


def _store(content):
    digest = hashlib.sha384(content).hexdigest()
    key = f"skills/{digest}"
    if default_storage.exists(key):
        if default_storage.size(key) == len(content):
            return digest
        default_storage.delete(key)
    default_storage.save(key, ContentFile(content))
    return digest


def import_uploads(apps, schema_editor):
    Skill = apps.get_model("skills", "Skill")
    SkillInvocation = apps.get_model("skills", "SkillInvocation")
    root = _uploads_folder()
    Skill.objects.update(uploaded_at=F("modified"))
    for skill in Skill.objects.filter(scope="global"):
        SkillInvocation.objects.filter(source="global", name=skill.name, created__gte=skill.created).update(skill=skill)
        content = _read_upload(root, skill.name)
        if content is None:
            logger.error(
                "Skill '%s' has no files to import: no run loads it until its ZIP is uploaded again", skill.name
            )
            continue
        Skill.objects.filter(pk=skill.pk).update(
            archive_digest=_store(content), size_bytes=len(content), summary=_summary(content, skill.name)
        )


def delete_personal_skills(apps, schema_editor):
    apps.get_model("skills", "Skill").objects.filter(scope="user").delete()


class Migration(migrations.Migration):
    dependencies = [("skills", "0006_skill")]

    operations = [migrations.RunPython(import_uploads, delete_personal_skills)]
