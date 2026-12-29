from __future__ import annotations

import io
import logging
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError

import pytest
from skills.catalog import CatalogSkill, SkillCatalog, SkillOrigin
from skills.models import Skill, SkillInvocation, SkillScope
from skills.services import SkillChangedError, SkillPackage, SkillService, list_builtins, record_invocation
from skills.storage import SkillArchive

from tests.unit_tests.conftest import write_skill


def test_list_builtins_returns_dicts_with_name_and_description():
    builtins = list_builtins()
    assert builtins, "expected at least one shipped built-in skill"
    sample = builtins[0]
    assert set(sample.keys()) >= {"name", "description"}
    # Sanity: every name is a non-empty string
    for entry in builtins:
        assert entry["name"]
        # Description may be empty if a built-in lacks frontmatter, but it
        # should always be a string.
        assert isinstance(entry["description"], str)


@pytest.mark.django_db(transaction=True)
async def test_record_invocation_warns_on_unclassified_path(caplog):
    """A REPO classification on a path that doesn't look like a per-repo
    .agents/skills layout should surface a warning so a new skill location
    doesn't silently land in the REPO bucket."""
    rt = _runtime()
    caplog.set_level(logging.WARNING, logger="daiv.skills")
    await record_invocation(name="weird", skill_path="/some/weird/location/weird/SKILL.md", runtime=rt)
    assert any("unclassified skill path" in rec.message for rec in caplog.records)


RUN_ID = "5b1d2f8e-0000-4000-8000-000000000001"


def _runtime(
    *,
    repo_slug: str = "org/repo",
    thread_id: str | None = None,
    skills: SkillCatalog | None = None,
    run_id: str = RUN_ID,
    call: str = "call-1",
) -> MagicMock:
    rt = MagicMock()
    rt.context.repository.slug = repo_slug
    rt.context.skills = skills or SkillCatalog()
    rt.context.run_id = run_id
    rt.tool_call_id = call
    rt.config = {"configurable": {"thread_id": thread_id or str(uuid.uuid4())}}
    return rt


def _catalog(name: str, origin: SkillOrigin, skill_id: int | None = None) -> SkillCatalog:
    return SkillCatalog((CatalogSkill(name, origin, "x", MagicMock(), skill_id=skill_id),))


@pytest.mark.django_db(transaction=True)
async def test_record_invocation_creates_row():
    tid = str(uuid.uuid4())
    rt = _runtime(repo_slug="org/repo", thread_id=tid, skills=_catalog("code-review", SkillOrigin.BUILTIN))
    await record_invocation(name="code-review", skill_path="/workspace/skills/code-review/SKILL.md", runtime=rt)
    row = await SkillInvocation.objects.aget()
    assert row.name == "code-review"
    assert row.source == SkillInvocation.Source.BUILTIN
    assert row.repo_slug == "org/repo"
    assert str(row.thread_id) == tid
    assert (str(row.run_id), row.tool_call_id, row.skill_id, row.plugin_id) == (RUN_ID, "call-1", None, None)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("origin", SkillOrigin)
async def test_a_use_takes_its_source_from_the_runs_skills(origin):
    rt = _runtime(skills=_catalog("demo", origin))

    await record_invocation(name="demo", skill_path="/workspace/skills/demo/SKILL.md", runtime=rt)

    assert (await SkillInvocation.objects.aget()).source == origin.value


@pytest.mark.django_db(transaction=True)
async def test_a_repository_skill_is_not_the_runs_skill_of_the_same_name(caplog):
    rt = _runtime(skills=_catalog("demo", SkillOrigin.BUILTIN))

    await record_invocation(name="demo", skill_path="/workspace/repo/.agents/skills/demo/SKILL.md", runtime=rt)

    assert (await SkillInvocation.objects.aget()).source == SkillInvocation.Source.REPO
    assert caplog.records == []


@pytest.mark.django_db(transaction=True)
async def test_each_run_of_a_session_records_its_own_run_call_and_skill():
    skill = await Skill.objects.acreate(name="code-review", size_bytes=1, file_count=1)
    thread_id = str(uuid.uuid4())
    runs = {call: str(uuid.uuid4()) for call in ("call-a", "call-b")}

    for call, run_id in runs.items():
        rt = _runtime(
            thread_id=thread_id,
            skills=_catalog("code-review", SkillOrigin.UPLOADED, skill.pk),
            run_id=run_id,
            call=call,
        )
        await record_invocation("code-review", "/workspace/skills/code-review/SKILL.md", rt)

    uses = [use async for use in SkillInvocation.objects.order_by("tool_call_id")]
    assert {use.tool_call_id: str(use.run_id) for use in uses} == runs
    assert {use.skill_id for use in uses} == {skill.pk}


@pytest.mark.django_db(transaction=True)
async def test_a_skill_deleted_during_the_run_is_still_recorded_without_it(caplog):
    rt = _runtime(skills=_catalog("gone", SkillOrigin.UPLOADED, skill_id=1))
    create, refused = SkillInvocation.objects.acreate, []

    async def refuse_the_deleted_skill(**fields):
        if fields.get("skill_id"):
            refused.append(fields["skill_id"])
            raise IntegrityError("no such skill")
        return await create(**fields)

    with patch.object(SkillInvocation.objects, "acreate", new=refuse_the_deleted_skill):
        await record_invocation("gone", "/workspace/skills/gone/SKILL.md", rt)

    use = await SkillInvocation.objects.aget()
    assert (use.name, use.source, use.skill_id, refused) == ("gone", "global", None, [1])
    assert caplog.records == []


@pytest.mark.django_db(transaction=True)
async def test_two_people_using_their_own_plugins_of_one_name_record_their_own(member_user, admin_user):
    for plugin_id in (11, 12):
        await record_invocation(
            "demo:hello",
            "/workspace/plugins/demo/skills/hello/SKILL.md",
            _runtime(),
            source=SkillInvocation.Source.PLUGIN,
            plugin_id=plugin_id,
        )

    assert {use.plugin_id async for use in SkillInvocation.objects.all()} == {11, 12}


@pytest.mark.django_db(transaction=True)
async def test_record_invocation_keeps_a_plugin_skills_full_name_and_source(caplog):
    name = f"{'p' * 128}:{'folder:' * 10}migrate"
    await record_invocation(
        name=name,
        skill_path="/workspace/plugins/p/commands/migrate.md",
        runtime=_runtime(),
        source=SkillInvocation.Source.PLUGIN,
    )

    row = await SkillInvocation.objects.aget()
    row.clean_fields()
    assert (row.name, row.source) == (name, "plugin")
    assert "unclassified" not in caplog.text


@pytest.mark.django_db(transaction=True)
async def test_record_invocation_swallows_db_errors(caplog):
    from django.db import DatabaseError

    rt = _runtime()
    with patch.object(SkillInvocation.objects, "acreate", new=AsyncMock(side_effect=DatabaseError("db down"))):
        # Must not raise — telemetry failure cannot abort a skill invocation.
        await record_invocation(name="anything", skill_path="/workspace/skills/anything/SKILL.md", runtime=rt)
    assert any("Failed to record skill invocation" in rec.message for rec in caplog.records)


@pytest.mark.django_db(transaction=True)
async def test_record_invocation_swallows_missing_thread_id(caplog):
    rt = _runtime()
    rt.config = {"configurable": {}}  # no thread_id
    await record_invocation(name="anything", skill_path="/workspace/skills/anything/SKILL.md", runtime=rt)
    # No row created and the failure was logged.
    assert await SkillInvocation.objects.acount() == 0
    assert any("Failed to record skill invocation" in rec.message for rec in caplog.records)


@pytest.mark.django_db(transaction=True)
async def test_record_invocation_swallows_none_config(caplog):
    """A None runtime.config subscripted yields TypeError, not KeyError. The
    handler must still swallow it so a broken runtime can't abort the agent."""
    rt = _runtime()
    rt.config = None
    await record_invocation(name="anything", skill_path="/workspace/skills/anything/SKILL.md", runtime=rt)
    assert await SkillInvocation.objects.acount() == 0
    assert any("Failed to record skill invocation" in rec.message for rec in caplog.records)


def test_site_model_entries_counts_a_level_only_detector_entry():
    from skills.services import site_model_entries

    from core.model_choice import EMPTY_CHOICE, ModelChoice

    snapshot = MagicMock(agent_skill_models={}, agent_subagent_models={"cr-tests": ModelChoice(thinking_level="low")})

    assert site_model_entries("code-review", snapshot) == (EMPTY_CHOICE, 1)


def _package(content: bytes) -> SkillPackage:
    return SkillPackage.inspect(io.BytesIO(content))


def _stored(media) -> set[str]:
    return set(media.listdir("skills")[1]) if media.exists("skills") else set()


@pytest.mark.django_db
class TestSkillService:
    def test_an_upload_stores_its_zip_unchanged_and_needs_no_mounted_folder(
        self, admin_user, build_skill_zip, media, monkeypatch
    ):
        monkeypatch.setattr("skills.conf.settings.CUSTOM_SKILLS_PATH", None)
        content = build_skill_zip(extra_files={"scripts/run.py": b"print()"})

        skill = SkillService(admin_user).upload(_package(content), replaces=None)

        assert SkillArchive.load(skill.archive_digest).content == content
        assert (skill.scope, skill.user, skill.uploaded_by) == (SkillScope.GLOBAL, None, admin_user)
        assert (skill.size_bytes, skill.file_count) == (len(content), 2)

    def test_a_replacement_keeps_the_row_and_drops_the_old_zip(self, upload, media, django_capture_on_commit_callbacks):
        first = upload(description="v1")
        with django_capture_on_commit_callbacks(execute=True):
            second = upload(description="v2")

        assert (second.pk, second.description) == (first.pk, "v2")
        assert second.uploaded_at > first.uploaded_at
        assert _stored(media) == {second.archive_digest}

    def test_a_deletion_drops_the_zip_that_is_there_by_then(
        self, upload, admin_user, media, django_capture_on_commit_callbacks
    ):
        seen = upload(description="v1")
        with django_capture_on_commit_callbacks(execute=True):
            upload(description="v2")
            SkillService(admin_user).delete(seen)

        assert not Skill.objects.exists()
        assert _stored(media) == set()

    @pytest.mark.parametrize("taken", [True, False], ids=["another-has-the-name", "the-seen-one-is-gone"])
    def test_an_upload_that_would_replace_what_the_person_did_not_see_stores_nothing(
        self, admin_user, upload, build_skill_zip, media, taken
    ):
        seen = upload(description="v1")
        if taken:
            upload(description="v2")
        else:
            Skill.objects.all().delete()
        before = _stored(media)

        with pytest.raises(SkillChangedError):
            SkillService(admin_user).upload(_package(build_skill_zip(description="v3")), replaces=seen.version)

        assert _stored(media) == before
        assert [skill.description for skill in Skill.objects.all()] == (["v2"] if taken else [])

    def test_a_name_someone_else_took_meanwhile_is_a_change_and_leaves_no_zip(self, admin_user, build_skill_zip, media):
        with patch.object(Skill, "save", side_effect=IntegrityError("taken")), pytest.raises(SkillChangedError):
            SkillService(admin_user).upload(_package(build_skill_zip()), replaces=None)

        assert _stored(media) == set()

    def test_a_failed_upload_leaves_no_zip_behind(self, admin_user, build_skill_zip, media):
        with patch.object(Skill, "save", side_effect=OSError("disk full")), pytest.raises(OSError, match="disk full"):
            SkillService(admin_user).upload(_package(build_skill_zip()), replaces=None)

        assert _stored(media) == set()
        assert not Skill.objects.exists()

    def test_a_member_can_change_nothing(self, member_user, upload, build_skill_zip, media):
        skill = upload(description="v1")
        service = SkillService(member_user)

        with pytest.raises(PermissionDenied):
            service.upload(_package(build_skill_zip(skill_name="mine")), replaces=None)
        with pytest.raises(PermissionDenied):
            service.upload(_package(build_skill_zip(description="v2")), replaces=skill.version)
        with pytest.raises(PermissionDenied):
            service.delete(skill)

        assert [(row.name, row.description) for row in Skill.objects.all()] == [("demo", "v1")]
        assert _stored(media) == {skill.archive_digest}

    def test_nobody_deletes_another_persons_skill_as_a_shared_one(self, admin_user, member_user):
        personal = Skill.objects.create(
            name="mine", scope=SkillScope.USER, user=member_user, size_bytes=1, file_count=1
        )

        with pytest.raises(PermissionDenied):
            SkillService(admin_user).delete(personal)

        assert Skill.objects.filter(pk=personal.pk).exists()

    @pytest.mark.parametrize("action", ["replace", "delete"])
    def test_what_an_old_upload_left_goes_and_a_mounted_folder_stays(
        self, upload, admin_user, skill_roots, action, django_capture_on_commit_callbacks
    ):
        _, custom = skill_roots
        skill = upload()
        for name in ("demo", "mounted"):
            write_skill(custom, name, "x")
        (custom / ".zips").mkdir()
        (custom / ".zips" / "demo.zip").write_bytes(b"old")

        with django_capture_on_commit_callbacks(execute=True):
            if action == "replace":
                upload(description="v2")
            else:
                SkillService(admin_user).delete(skill)

        assert not (custom / "demo").exists()
        assert not (custom / ".zips" / "demo.zip").exists()
        assert (custom / "mounted" / "SKILL.md").exists()
