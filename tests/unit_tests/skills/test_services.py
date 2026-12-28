from __future__ import annotations

import io
import logging
import uuid
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError
from django.db.models.sql.compiler import SQLCompiler

import pytest
from skills.catalog import CatalogSkill, SkillCatalog, SkillOrigin
from skills.constants import MAX_PERSONAL_SKILLS
from skills.models import DisabledBuiltinSkill, Skill, SkillInvocation, SkillScope, SkillVersion
from skills.services import (
    AlwaysOnError,
    SkillChangedError,
    SkillLimitError,
    SkillPackage,
    SkillService,
    record_invocation,
)
from skills.storage import SkillArchive

from accounts.models import Role, User
from core.model_choice import EMPTY_CHOICE, ModelChoice
from core.models import LoadStatus
from tests.unit_tests.conftest import write_skill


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
    owner_id = 1 if origin == SkillOrigin.PERSONAL else None
    skill = CatalogSkill(name, origin, "x", MagicMock(), skill_id=skill_id, owner_id=owner_id)
    return SkillCatalog((skill,), person_id=1)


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

        skill = SkillService(admin_user).upload(_package(content), scope=SkillScope.GLOBAL, replaces=None)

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
            SkillService(admin_user).upload(
                _package(build_skill_zip(description="v3")), scope=SkillScope.GLOBAL, replaces=seen.version
            )

        assert _stored(media) == before
        assert [skill.description for skill in Skill.objects.all()] == (["v2"] if taken else [])

    def test_a_name_someone_else_took_meanwhile_is_a_change_and_leaves_no_zip(self, admin_user, build_skill_zip, media):
        with patch.object(Skill, "save", side_effect=IntegrityError("taken")), pytest.raises(SkillChangedError):
            SkillService(admin_user).upload(_package(build_skill_zip()), scope=SkillScope.GLOBAL, replaces=None)

        assert _stored(media) == set()

    def test_a_failed_upload_leaves_no_zip_behind(self, admin_user, build_skill_zip, media):
        with patch.object(Skill, "save", side_effect=OSError("disk full")), pytest.raises(OSError, match="disk full"):
            SkillService(admin_user).upload(_package(build_skill_zip()), scope=SkillScope.GLOBAL, replaces=None)

        assert _stored(media) == set()
        assert not Skill.objects.exists()

    def test_a_member_can_change_no_shared_skill(self, member_user, upload, build_skill_zip, media):
        skill = upload(description="v1")
        service = SkillService(member_user)
        new, over = (_package(build_skill_zip(skill_name=name, description="v2")) for name in ("mine", "demo"))

        for attempt in (
            lambda: service.upload(new, scope=SkillScope.GLOBAL, replaces=None),
            lambda: service.upload(over, scope=SkillScope.GLOBAL, replaces=skill.version),
            lambda: service.upload(over, scope=SkillScope.USER, replaces=skill.version),
            lambda: service.delete(skill),
        ):
            with pytest.raises(PermissionDenied):
                attempt()

        assert [(row.name, row.description) for row in Skill.objects.all()] == [("demo", "v1")]
        assert _stored(media) == {skill.archive_digest}

    @pytest.mark.parametrize("scope", SkillScope)
    def test_an_admin_can_not_change_a_member_s_skill(self, admin_user, member_user, upload, build_skill_zip, scope):
        skill = upload(owner=member_user, description="v1")
        service = SkillService(admin_user)

        with pytest.raises(PermissionDenied):
            service.upload(_package(build_skill_zip(description="v2")), scope=scope, replaces=skill.version)
        with pytest.raises(PermissionDenied):
            service.delete(skill)

        assert [(row.user, row.description) for row in Skill.objects.all()] == [(member_user, "v1")]

    def test_naming_a_skill_the_person_may_not_see_tells_nothing_of_it(
        self, member_user, admin_user, upload, build_skill_zip
    ):
        skill = upload(owner=admin_user)

        for version in (skill.version, SkillVersion(skill.pk + 1000, "x")):
            with pytest.raises(SkillChangedError):
                SkillService(member_user).upload(_package(build_skill_zip()), scope=SkillScope.USER, replaces=version)

    def test_a_personal_upload_is_its_owner_s_and_active(self, member_user, upload):
        skill = upload(owner=member_user)

        assert (skill.scope, skill.user, skill.uploaded_by) == (SkillScope.USER, member_user, None)
        assert skill.status == LoadStatus.ACTIVE

    def test_replacing_or_deleting_one_s_own_leaves_the_namesakes(self, admin_user, member_user, upload):
        shared = upload(description="shared")
        theirs = upload(owner=admin_user, description="theirs")
        first = upload(owner=member_user, description="v1")

        second = upload(owner=member_user, description="v2")
        SkillService(member_user).delete(second)

        assert second.pk == first.pk
        assert set(Skill.objects.values_list("pk", "description")) == {(shared.pk, "shared"), (theirs.pk, "theirs")}

    def test_a_fifty_first_skill_is_refused_and_a_replacement_or_one_for_everyone_is_not(
        self, admin_user, upload, fill_skills, media
    ):
        fill_skills(admin_user)

        with pytest.raises(SkillLimitError, match="You have 50 skills"):
            upload("one-more", owner=admin_user)
        assert _stored(media) == set()

        upload("own-7", owner=admin_user)
        upload("one-more")
        assert Skill.objects.of_owner(admin_user, SkillScope.USER).count() == MAX_PERSONAL_SKILLS

    def test_a_person_s_zips_are_refused_over_50_mb_and_a_replacement_counts_once(
        self, admin_user, member_user, upload, build_skill_zip
    ):
        mib = 1024 * 1024
        for name, size in (("big", 5 * mib), ("rest", 43 * mib)):
            Skill.objects.create(name=name, scope=SkillScope.USER, user=member_user, size_bytes=size, file_count=1)
        package = _package(build_skill_zip())
        service = SkillService(member_user)

        with pytest.raises(SkillLimitError, match="over 50 MB in total"):
            service.check_limits(replace(package, zip_size_bytes=3 * mib))
        service.check_limits(replace(package, zip_size_bytes=2 * mib))
        service.check_limits(replace(package, name="big", zip_size_bytes=4 * mib))
        SkillService(admin_user).check_limits(replace(package, zip_size_bytes=5 * mib))

        with pytest.raises(SkillLimitError):
            service.upload(replace(package, zip_size_bytes=3 * mib), scope=SkillScope.USER, replaces=None)

    def test_the_limits_are_checked_with_the_person_locked(self, member_user, upload):
        steps = []
        compile_sql, check_limits = SQLCompiler.as_sql, SkillService.check_limits

        def note_lock(compiler, *args, **kwargs):
            if compiler.query.select_for_update:
                steps.append(compiler.query.model)
            return compile_sql(compiler, *args, **kwargs)

        def note_check(service, package):
            steps.append("limits")
            check_limits(service, package)

        with patch.object(SQLCompiler, "as_sql", note_lock), patch.object(SkillService, "check_limits", note_check):
            upload(owner=member_user)

        assert steps == [User, Skill, "limits"]

    def test_an_old_upload_of_a_shared_namesake_stays_when_a_personal_skill_changes(
        self, member_user, upload, skill_roots, django_capture_on_commit_callbacks
    ):
        _, custom = skill_roots
        write_skill(custom, "demo", "x")
        (custom / ".zips").mkdir()
        (custom / ".zips" / "demo.zip").write_bytes(b"old")

        with django_capture_on_commit_callbacks(execute=True):
            SkillService(member_user).delete(upload(owner=member_user))

        assert (custom / "demo").exists()
        assert (custom / ".zips" / "demo.zip").exists()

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


@pytest.mark.django_db
class TestStatus:
    def test_an_owner_sets_the_status_of_their_own_and_keeps_the_rest(self, member_user, upload):
        skill = upload("notes", owner=member_user)
        before = Skill.objects.filter(pk=skill.pk).values().get()

        SkillService(member_user).set_status(skill, LoadStatus.DISABLED)

        after = Skill.objects.filter(pk=skill.pk).values().get()
        assert after["modified"] > before["modified"]
        assert {key for key in after if after[key] != before[key]} == {"status", "modified"}

    def test_only_its_owner_may(self, admin_user, member_user, other_user, upload):
        shared, personal = upload("demo"), upload("notes", owner=member_user)

        for user, skill in ((member_user, shared), (admin_user, personal), (other_user, personal)):
            with pytest.raises(PermissionDenied):
                SkillService(user).set_status(skill, LoadStatus.DISABLED)

        assert not Skill.objects.filter(status=LoadStatus.DISABLED).exists()

    def test_a_skill_deleted_meanwhile_does_not_exist(self, admin_user, upload):
        skill = upload("demo")
        Skill.objects.all().delete()

        with pytest.raises(Skill.DoesNotExist):
            SkillService(admin_user).set_status(skill, LoadStatus.DISABLED)

    def test_two_admins_disabling_a_built_in_skill_agree(self, admin_user):
        second = User.objects.create_user("second", "second@x.test", "x", role=Role.ADMIN)

        for user in (admin_user, second):
            SkillService(user).set_builtin_status("init", LoadStatus.DISABLED)

        assert DisabledBuiltinSkill.objects.get().disabled_by == admin_user
        for user in (admin_user, second):
            SkillService(user).set_builtin_status("init", LoadStatus.ACTIVE)
        assert not DisabledBuiltinSkill.objects.exists()

    def test_a_member_sets_no_built_in_one(self, member_user):
        for status in (LoadStatus.DISABLED, LoadStatus.ACTIVE):
            with pytest.raises(PermissionDenied):
                SkillService(member_user).set_builtin_status("init", status)

    def test_the_built_in_plan_stays_on(self, admin_user):
        with pytest.raises(AlwaysOnError):
            SkillService(admin_user).set_builtin_status("plan", LoadStatus.DISABLED)

        assert not DisabledBuiltinSkill.objects.exists()

    def test_a_replacement_stays_disabled(self, admin_user, upload):
        SkillService(admin_user).set_status(upload("demo"), LoadStatus.DISABLED)

        assert upload("demo", description="v2").status == LoadStatus.DISABLED


@pytest.mark.django_db
class TestSetModel:
    CHOICE = ModelChoice("openai:gpt-5.4", "low")

    def test_its_owner_and_an_admin_set_that_of_a_personal_one_and_nothing_else(self, admin_user, member_user, upload):
        skill = upload(owner=member_user)
        kept = {"archive_digest": skill.archive_digest, "status": skill.status, "user": skill.user}

        for user, choice in ((member_user, self.CHOICE), (admin_user, ModelChoice(thinking_level="off"))):
            SkillService(user).set_model(skill, choice)
            skill.refresh_from_db()
            assert skill.choice == choice
            assert {field: getattr(skill, field) for field in kept} == kept

    def test_nobody_else_may_and_nobody_sets_a_shared_one_s(self, admin_user, member_user, other_user, upload):
        shared, own = upload(), upload(owner=member_user)

        for user, skill in ((other_user, own), (member_user, shared), (admin_user, shared)):
            with pytest.raises(PermissionDenied):
                SkillService(user).set_model(skill, self.CHOICE)
        assert not Skill.objects.exclude(model="").exists()

    def test_of_a_skill_deleted_meanwhile_does_not_exist(self, member_user, upload):
        skill = upload(owner=member_user)
        Skill.objects.all().delete()

        with pytest.raises(Skill.DoesNotExist):
            SkillService(member_user).set_model(skill, self.CHOICE)

    def test_a_replacement_keeps_it_and_a_deletion_drops_it(self, member_user, upload):
        skill = upload(owner=member_user)
        SkillService(member_user).set_model(skill, self.CHOICE)

        replaced = upload(owner=member_user, description="v2")
        assert (replaced.pk, Skill.objects.get().choice) == (skill.pk, self.CHOICE)

        SkillService(member_user).delete(replaced)
        assert upload(owner=member_user).choice == EMPTY_CHOICE

    def test_only_the_owner_s_runs_take_it(self, admin_user, member_user, other_user, upload):
        """Namesakes: an admin's choice on one member's skill reaches no other person's."""
        skill, _ = upload("notes", owner=member_user), upload("notes", owner=other_user)

        SkillService(admin_user).set_model(skill, self.CHOICE)

        choices = [SkillCatalog.for_user(user.pk).loading["notes"].choice for user in (member_user, other_user)]
        assert choices == [self.CHOICE, EMPTY_CHOICE]
