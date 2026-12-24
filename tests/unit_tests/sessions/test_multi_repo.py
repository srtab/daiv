from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async
from sandbox_envs.models import SandboxEnvironment, Visibility
from sessions.admission import AdmissionError, RepoAccessError
from sessions.models import ArchivedMerge, Run, RunStatus, Session, SessionOrigin, SessionRepository, SessionSubmodule
from sessions.multi_repo import (
    THREAD_NOT_FOUND,
    FetchedSubmodule,
    SharedSessionError,
    _asubmit_shared_session_run,
    ais_multi_repo,
    aload_extra_repos,
    aload_submodules,
    apersist_extra_repo_state,
    apersist_submodule_state,
    arecord_fetched_submodules,
    asubmit_jobs,
    max_session_repositories,
    validate_shared_repos,
)
from sessions.services import RepoTarget

from automation.agent.references import RefIn
from codebase.authorization import RepositoryAccessDenied
from codebase.base import MergeRequestDiffStats
from tests.unit_tests.sessions.conftest import amake_merged_ownership, make_task_result

pytestmark = pytest.mark.django_db(transaction=True)


async def _enqueue_task(*args, **kwargs) -> MagicMock:
    row = await sync_to_async(make_task_result)(status="READY")
    return MagicMock(id=row.id)


@pytest.fixture
def enqueue():
    with patch("sessions.queue.run_job_task") as task, patch("sessions.services.generate_batch_title_task") as title:
        task.aenqueue = AsyncMock(side_effect=_enqueue_task)
        title.aenqueue = AsyncMock()
        yield task.aenqueue


@pytest.fixture
def envs(member_user):
    return [
        SandboxEnvironment.objects.create(
            scope=Visibility.USER, user=member_user, name=name, base_image="alpine:latest"
        )
        for name in ("a", "b")
    ]


async def _submit(user, repos, **kwargs):
    return await _asubmit_shared_session_run(
        user=user, prompt="fix", repos=repos, trigger_type=SessionOrigin.API_JOB, **kwargs
    )


async def _new_session(user):
    result = await _submit(user, [RepoTarget("g/app", "dev"), RepoTarget("g/mod"), RepoTarget("g/lib")])
    (run,) = result.runs
    return run.session_id


async def test_new_shared_session_has_one_run_on_main_and_rows_for_the_rest(member_user, enqueue, envs):
    env_a, env_b = envs
    result = await _submit(
        member_user, [RepoTarget("g/app", "dev", str(env_a.id)), RepoTarget("g/mod", "", str(env_b.id))]
    )

    (run,) = result.runs
    assert (run.repo_id, run.ref, str(run.sandbox_environment_id)) == ("g/app", "dev", str(env_a.id))
    rows = [r async for r in SessionRepository.objects.filter(session=run.session_id)]
    assert [(r.position, r.repo_id, r.ref, r.sandbox_environment_id) for r in rows] == [(1, "g/mod", "", env_b.id)]
    assert enqueue.await_count == 1
    assert await ais_multi_repo(run.session_id)


async def test_load_extra_repos_is_ordered_by_position(member_user, enqueue):
    thread_id = await _new_session(member_user)

    assert [r.repo_id for r in await aload_extra_repos(thread_id)] == ["g/mod", "g/lib"]


@pytest.mark.parametrize(
    ("repos", "continuation", "match"),
    [
        ([RepoTarget("g/a"), RepoTarget("g/a")], False, ""),
        ([], False, ""),
        ([RepoTarget("g/app"), RepoTarget("g/mod", prompt="other")], False, r"repos\[\]\.prompt"),
        ([RepoTarget("g/app", "other")], True, "cannot set a ref"),
    ],
    ids=["dup", "empty", "per-repository-prompt", "ref-on-continuation"],
)
def test_rejects_an_invalid_shared_session(repos, continuation, match):
    with pytest.raises(SharedSessionError, match=match):
        validate_shared_repos(repos, continuation=continuation)


@pytest.mark.parametrize(("configured", "expected"), [(3, 3), (5, 5), (1, 2), (50, 20)])
def test_the_session_limit_is_the_setting_clamped_to_two_and_twenty(configured, expected):
    with patch("sessions.multi_repo.site_settings", MagicMock(jobs_max_session_repositories=configured)):
        assert max_session_repositories() == expected


def test_a_new_shared_session_over_the_limit_is_refused():
    with (
        patch("sessions.multi_repo.site_settings", MagicMock(jobs_max_session_repositories=3)),
        pytest.raises(SharedSessionError, match="at most 3 repositories"),
    ):
        validate_shared_repos([RepoTarget(f"g/r{i}") for i in range(4)], continuation=False)


def test_a_continuation_over_a_lowered_limit_is_accepted():
    with patch("sessions.multi_repo.site_settings", MagicMock(jobs_max_session_repositories=2)):
        validate_shared_repos([RepoTarget(f"g/r{i}") for i in range(4)], continuation=True)


@pytest.mark.parametrize(("handoff", "chat", "expected"), [("100", "50", 20), ("1", "5", 5)])
def test_the_chat_limit_ignores_the_hand_off_limit(monkeypatch, handoff, chat, expected):
    monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", handoff)
    monkeypatch.setenv("DAIV_JOBS_MAX_SESSION_REPOSITORIES", chat)

    assert max_session_repositories() == expected


async def test_every_repositorys_references_join_the_session(member_user, enqueue):
    result = await _submit(
        member_user,
        [RepoTarget("g/app"), RepoTarget("g/mod", references=(RefIn(key="DAIV-1V", provider="sentry"),))],
        references=[RefIn(key="PROJ-1", provider="jira")],
    )

    session = await Session.objects.aget(pk=result.runs[0].session_id)
    assert sorted(ref.key for ref in session.external_references()) == ["DAIV-1V", "PROJ-1"]


async def test_failed_row_creation_leaves_no_run_behind(member_user, enqueue):
    with patch("sessions.multi_repo.SessionRepository.objects.bulk_create", side_effect=RuntimeError("boom")):
        result = await _submit(member_user, [RepoTarget("g/app"), RepoTarget("g/mod")])

    assert result.runs == []
    assert "RunCreationFailed" in result.failed[0].error
    assert await Run.objects.acount() == 0
    assert await Session.objects.acount() == 0


@pytest.mark.parametrize(
    "repos", [[RepoTarget("g/app")], [RepoTarget("g/app"), RepoTarget("g/mod"), RepoTarget("g/lib")]]
)
async def test_continuation_accepts_main_alone_or_identical_list(member_user, enqueue, repos):
    thread_id = await _new_session(member_user)
    await Run.objects.filter(session_id=thread_id).aupdate(status=RunStatus.SUCCESSFUL)

    result = await _submit(member_user, repos, thread_id=thread_id)

    (run,) = result.runs
    assert (run.session_id, run.repo_id, run.ref) == (thread_id, "g/app", "dev")
    assert await SessionRepository.objects.filter(session_id=thread_id).acount() == 2


@pytest.mark.parametrize(
    "repos",
    [
        [RepoTarget("g/app"), RepoTarget("g/lib"), RepoTarget("g/mod")],
        [RepoTarget("g/app"), RepoTarget("g/mod")],
        [RepoTarget("g/app"), RepoTarget("g/mod"), RepoTarget("g/lib"), RepoTarget("g/new")],
        [RepoTarget("g/other")],
    ],
)
async def test_continuation_rejects_other_repository_lists(member_user, enqueue, repos):
    thread_id = await _new_session(member_user)

    with pytest.raises(SharedSessionError):
        await _submit(member_user, repos, thread_id=thread_id)

    assert await Run.objects.filter(session_id=thread_id).acount() == 1
    assert await SessionRepository.objects.filter(session_id=thread_id).acount() == 2


async def test_mcp_overrides_land_on_a_new_session_and_change_on_its_continuation(member_user, enqueue):
    result = await _submit(member_user, [RepoTarget("g/app"), RepoTarget("g/mod")], mcp_overrides={"grafana": "on"})
    thread_id = result.runs[0].session_id
    assert (await Session.objects.aget(pk=thread_id)).mcp_overrides == {"grafana": "on"}
    await Run.objects.filter(session_id=thread_id).aupdate(status=RunStatus.SUCCESSFUL)

    await _submit(member_user, [RepoTarget("g/app")], thread_id=thread_id, mcp_overrides={"grafana": "off"})

    assert (await Session.objects.aget(pk=thread_id)).mcp_overrides == {"grafana": "off"}


async def test_a_hand_offs_plugin_switches_land_on_every_session_it_starts(member_user, enqueue):
    result = await asubmit_jobs(
        user=member_user,
        prompt="p",
        repos=[RepoTarget("g/app"), RepoTarget("g/mod")],
        shared=False,
        thread_id=None,
        agent_model="",
        agent_thinking_level="",
        environment=None,
        muted=None,
        trigger_type=SessionOrigin.UI_JOB,
        references=None,
        plugin_overrides={"devkit": "off"},
    )

    sessions = Session.objects.filter(pk__in=[run.session_id for run in result.runs])
    assert [session.plugin_overrides async for session in sessions] == [{"devkit": "off"}, {"devkit": "off"}]


async def test_continuation_queues_behind_an_active_run(member_user, enqueue):
    thread_id = await _new_session(member_user)
    enqueue.reset_mock()

    result = await _submit(member_user, [RepoTarget("g/app")], thread_id=thread_id)

    assert result.runs[0].status == RunStatus.QUEUED
    enqueue.assert_not_awaited()


async def test_a_shared_flag_on_a_single_repo_thread_continues_it_as_one(member_user, enqueue):
    """A one-repository ``shared_session`` stores no extra repositories; its continuation is an ordinary one."""
    thread_id = str(uuid.uuid4())
    await Session.objects.acreate(thread_id=thread_id, origin=SessionOrigin.API_JOB, repo_id="g/app", user=member_user)
    admission = MagicMock(targets=[RepoTarget("g/app")], agent_model="", agent_thinking_level="")

    with (
        patch("sessions.multi_repo.aadmit", AsyncMock(return_value=admission)),
        patch("sessions.multi_repo.asubmit_batch_runs", AsyncMock()) as batch,
        patch("sessions.multi_repo._asubmit_shared_session_run", AsyncMock()) as shared,
    ):
        await asubmit_jobs(
            user=member_user,
            repos=[RepoTarget("g/app")],
            shared=True,
            thread_id=thread_id,
            prompt="go on",
            agent_model=None,
            agent_thinking_level=None,
            environment=None,
            muted=None,
            trigger_type=SessionOrigin.API_JOB,
            references=None,
        )

    batch.assert_awaited_once()
    shared.assert_not_awaited()


def _submit_jobs(user, repos, **kwargs):
    return asubmit_jobs(
        user=user,
        repos=repos,
        prompt="fix",
        agent_model=None,
        agent_thinking_level=None,
        environment=None,
        muted=None,
        trigger_type=SessionOrigin.API_JOB,
        references=None,
        **kwargs,
    )


async def test_unknown_thread_is_rejected(member_user, enqueue):
    with pytest.raises(AdmissionError, match=THREAD_NOT_FOUND):
        await _submit_jobs(member_user, [RepoTarget("g/app")], shared=True, thread_id=str(uuid.uuid4()))


async def test_access_checked_for_every_repo(member_user, enqueue):
    with (
        patch("sessions.admission.assert_can_run", side_effect=RepositoryAccessDenied(["g/mod"])) as check,
        pytest.raises(RepoAccessError),
    ):
        await _submit_jobs(member_user, [RepoTarget("g/app"), RepoTarget("g/mod")], shared=True, thread_id=None)

    assert list(check.call_args.args[1]) == ["g/app", "g/mod"]
    assert await Run.objects.acount() == 0


async def test_a_hand_off_over_the_limit_is_refused_before_admission(member_user, enqueue):
    with (
        patch("sessions.validators.site_settings", MagicMock(jobs_max_handoff_repositories=3)),
        patch("sessions.multi_repo.aadmit") as admit,
        pytest.raises(AdmissionError, match="At most 3 repositories"),
    ):
        await _submit_jobs(member_user, [RepoTarget(f"g/r{i}") for i in range(4)], shared=False, thread_id=None)

    admit.assert_not_called()
    assert await Run.objects.acount() == 0


async def test_a_hand_off_limit_of_one_is_named_in_the_singular(member_user, enqueue):
    with (
        patch("sessions.validators.site_settings", MagicMock(jobs_max_handoff_repositories=1)),
        pytest.raises(AdmissionError, match=r"^At most 1 repository allowed per submission\.$"),
    ):
        await _submit_jobs(member_user, [RepoTarget("g/r0"), RepoTarget("g/r1")], shared=False, thread_id=None)


async def test_a_shared_session_is_held_to_the_session_limit_not_the_hand_off_one(member_user, enqueue):
    admission = MagicMock(targets=[RepoTarget("g/r0")], agent_model="", agent_thinking_level="", mcp_overrides=None)
    with (
        patch("sessions.validators.site_settings", MagicMock(jobs_max_handoff_repositories=1)),
        patch("sessions.multi_repo.aadmit", AsyncMock(return_value=admission)) as admit,
        patch("sessions.multi_repo._asubmit_shared_session_run", AsyncMock()),
    ):
        await _submit_jobs(member_user, [RepoTarget(f"g/r{i}") for i in range(3)], shared=True, thread_id=None)

    admit.assert_awaited_once()


async def test_a_jobs_continuation_keeps_its_full_list_after_the_limit_is_lowered(member_user, enqueue):
    thread_id = await _new_session(member_user)
    await Run.objects.filter(session_id=thread_id).aupdate(status=RunStatus.SUCCESSFUL)
    full_list = [RepoTarget("g/app"), RepoTarget("g/mod"), RepoTarget("g/lib")]

    with (
        patch("sessions.multi_repo.site_settings", MagicMock(jobs_max_session_repositories=2)),
        patch("sessions.admission.assert_can_run"),
        patch("automation.agent.validators.ensure_agent_model_available"),
    ):
        result = await _submit_jobs(member_user, full_list, shared=True, thread_id=thread_id)

    (run,) = result.runs
    assert run.session_id == thread_id


async def test_continuation_rechecks_access_on_every_stored_repo(member_user, enqueue):
    thread_id = await _new_session(member_user)
    await Run.objects.filter(session_id=thread_id).aupdate(status=RunStatus.SUCCESSFUL)

    with (
        patch("sessions.admission.assert_can_run", side_effect=RepositoryAccessDenied(["g/lib"])) as check,
        pytest.raises(RepoAccessError),
    ):
        await _submit(member_user, [RepoTarget("g/app")], thread_id=thread_id)

    assert list(check.call_args.args[1]) == ["g/app", "g/mod", "g/lib"]
    assert await Run.objects.filter(session_id=thread_id).acount() == 1


async def test_enqueue_failure_is_reported_as_failed(member_user):
    with patch("sessions.queue.run_job_task") as task:
        task.aenqueue = AsyncMock(side_effect=RuntimeError("down"))
        result = await _submit(member_user, [RepoTarget("g/app"), RepoTarget("g/mod")])

    assert result.runs == []
    assert result.failed[0].repo_id == "g/app"


def _publish(
    repo_id,
    *,
    iid=None,
    branch="",
    published=False,
    current_ref="",
    error=None,
    title="t",
    draft=False,
    diff_stats=None,
    **submodule,
):
    from automation.agent.git_state import RepoPublish
    from codebase.base import MergeRequest, User

    mr = (
        MergeRequest(
            repo_id=repo_id,
            merge_request_id=iid,
            source_branch=branch,
            target_branch="main",
            title=title,
            draft=draft,
            description="d",
            web_url=f"https://git/{repo_id}/-/merge_requests/{iid}",
            author=User(id=1, username="bot"),
        )
        if iid
        else None
    )
    return RepoPublish(
        repo_id=repo_id,
        merge_request=mr,
        published=published,
        current_ref=current_ref,
        error=error,
        diff_stats=diff_stats,
        **submodule,
    )


async def _session_with_rows(*repo_ids):
    session = await Session.objects.acreate(thread_id=str(uuid.uuid4()), origin=SessionOrigin.API_JOB, repo_id="g/main")
    for position, repo_id in enumerate(repo_ids, start=1):
        await SessionRepository.objects.acreate(session=session, position=position, repo_id=repo_id)
    return session


async def test_persist_extra_repo_state_keeps_each_branch_and_mr():
    session = await _session_with_rows("g/mod", "g/lib", "g/err")

    await apersist_extra_repo_state(
        session.thread_id,
        [
            _publish("g/mod", iid=7, branch="daiv/mod", published=True),
            _publish("g/lib", iid=8, branch="daiv/lib", published=True),
            _publish("g/err", error="boom", current_ref="daiv/err"),
            _publish("g/unknown", iid=9, branch="daiv/x", published=True),
        ],
    )

    rows = {row.repo_id: row for row in await aload_extra_repos(session.thread_id)}
    assert (rows["g/mod"].ref, rows["g/mod"].merge_request_iid) == ("daiv/mod", 7)
    assert rows["g/mod"].merge_request_web_url == "https://git/g/mod/-/merge_requests/7"
    assert (rows["g/lib"].ref, rows["g/lib"].merge_request_iid) == ("daiv/lib", 8)
    assert (rows["g/err"].ref, rows["g/err"].merge_request_iid) == ("", None)


async def test_persisting_a_publish_keeps_the_mr_title_draft_and_diff_stats():
    session = await _session_with_rows("g/mod")
    stats = MergeRequestDiffStats(lines_added=4, lines_removed=9, files_changed=1)

    await apersist_extra_repo_state(
        session.thread_id,
        [
            _publish(
                "g/mod",
                iid=17,
                branch="daiv/mod",
                published=True,
                title="Drop the redirect",
                draft=True,
                diff_stats=stats,
            )
        ],
    )

    row = await SessionRepository.objects.aget(session_id=session.thread_id, repo_id="g/mod")
    assert (row.merge_request_title, row.merge_request_draft) == ("Drop the redirect", True)
    assert row.diff_stats == {"lines_added": 4, "lines_removed": 9, "files_changed": 1}


async def test_a_long_merge_request_title_is_kept_whole():
    session = await _session_with_rows("g/mod")

    await apersist_extra_repo_state(
        session.thread_id, [_publish("g/mod", iid=17, branch="daiv/mod", published=True, title="x" * 300)]
    )

    row = await SessionRepository.objects.aget(session_id=session.thread_id, repo_id="g/mod")
    assert (row.merge_request_title, row.ref, row.merge_request_iid) == ("x" * 300, "daiv/mod", 17)


async def test_a_publish_without_diff_stats_keeps_the_stored_ones():
    session = await _session_with_rows("g/mod")
    stored = {"lines_added": 1, "lines_removed": 2, "files_changed": 3}
    await SessionRepository.objects.filter(session_id=session.thread_id).aupdate(diff_stats=stored)

    await apersist_extra_repo_state(session.thread_id, [_publish("g/mod", iid=17, branch="daiv/mod", published=True)])

    row = await SessionRepository.objects.aget(session_id=session.thread_id, repo_id="g/mod")
    assert row.diff_stats == stored


async def test_a_failed_publish_leaves_the_mr_details_alone():
    session = await _session_with_rows("g/mod")
    stored = {"lines_added": 1, "lines_removed": 2, "files_changed": 3}
    await SessionRepository.objects.filter(session_id=session.thread_id).aupdate(
        merge_request_title="Kept", merge_request_draft=True, diff_stats=stored
    )

    await apersist_extra_repo_state(
        session.thread_id,
        [
            _publish(
                "g/mod",
                iid=17,
                branch="daiv/mod",
                error="push rejected",
                title="New",
                diff_stats=MergeRequestDiffStats(lines_added=9),
            )
        ],
    )

    row = await SessionRepository.objects.aget(session_id=session.thread_id, repo_id="g/mod")
    assert (row.merge_request_title, row.merge_request_draft, row.diff_stats) == ("Kept", True, stored)


async def test_persist_extra_repo_state_without_an_mr():
    session = await _session_with_rows("g/pushed", "g/local", "g/detached")

    await apersist_extra_repo_state(
        session.thread_id,
        [
            _publish("g/pushed", published=True, current_ref="daiv/pushed"),
            _publish("g/local", published=False, current_ref="feat/local"),
            _publish("g/detached", published=False, current_ref=""),
        ],
    )

    refs = {row.repo_id: row.ref for row in await aload_extra_repos(session.thread_id)}
    assert refs == {"g/pushed": "", "g/local": "feat/local", "g/detached": ""}


async def test_a_branch_that_merged_during_the_run_is_not_put_back_on_its_row():
    session = await _session_with_rows("g/idle", "g/reviewed", "g/next")
    for repo_id, branch in (("g/idle", "daiv/idle"), ("g/next", "daiv/next")):
        await amake_merged_ownership(session, branch, repo_id=repo_id, merge_request_iid=3)
    await ArchivedMerge.objects.acreate(repo_id="g/reviewed", merge_request_iid=3)
    await SessionRepository.objects.filter(session=session).aupdate(merge_request_iid=3)

    await apersist_extra_repo_state(
        session.thread_id,
        [
            _publish("g/idle", current_ref="daiv/idle"),
            _publish("g/reviewed", current_ref="feat/theirs"),
            _publish("g/next", iid=4, branch="daiv/next-2", published=True),
        ],
    )

    refs = {row.repo_id: row.ref for row in await aload_extra_repos(session.thread_id)}
    assert refs == {"g/idle": "", "g/reviewed": "", "g/next": "daiv/next-2"}


def _sub(repo_id: str, path: str = "libs/core", **publish):
    return _publish(repo_id, submodule_path=path, root_repo_id="g/main", parent_repo_id="g/main", **publish)


async def _session_with_submodules(*repo_ids, **fields):
    session = await Session.objects.acreate(thread_id=str(uuid.uuid4()), origin=SessionOrigin.API_JOB, repo_id="g/main")
    for repo_id in repo_ids:
        await SessionSubmodule.objects.acreate(
            session=session, root_repo_id="g/main", parent_repo_id="g/main", path=f"libs/{repo_id}", repo_id=repo_id,
            **fields,
        )  # fmt: skip
    return session


async def test_record_fetched_submodules_adds_rows_only_for_repositories_the_session_lacks():
    session = await _session_with_submodules("g/known", recorded_sha="abc", ref="daiv/known")
    await SessionRepository.objects.acreate(session=session, position=1, repo_id="g/extra")

    await arecord_fetched_submodules(
        session.thread_id,
        [
            FetchedSubmodule("g/main", "g/main", "libs/core", "g/core"),
            FetchedSubmodule("g/extra", "g/extra", "vendor/core", "g/core"),
            FetchedSubmodule("g/main", "g/core", "libs/core/fmt", "g/fmt"),
            FetchedSubmodule("g/main", "g/main", "libs/self", "g/main"),
            FetchedSubmodule("g/main", "g/main", "libs/extra", "g/extra"),
            FetchedSubmodule("g/main", "g/main", "libs/elsewhere", "g/known"),
        ],
    )

    rows = {row.repo_id: row for row in await aload_submodules(session.thread_id)}
    assert set(rows) == {"g/known", "g/core", "g/fmt"}
    assert (rows["g/core"].root_repo_id, rows["g/core"].path) == ("g/main", "libs/core")
    assert (rows["g/fmt"].parent_repo_id, rows["g/fmt"].path) == ("g/core", "libs/core/fmt")
    assert (rows["g/known"].path, rows["g/known"].recorded_sha, rows["g/known"].ref) == (
        "libs/g/known", "abc", "daiv/known",
    )  # fmt: skip


async def test_persist_submodule_state_keeps_the_branch_merge_request_size_and_recorded_commit():
    session = await _session_with_submodules("g/core")
    stats = MergeRequestDiffStats(lines_added=2, lines_removed=1, files_changed=1)

    await apersist_submodule_state(
        session.thread_id,
        [
            _sub(
                "g/core", iid=12, branch="daiv/core", published=True, title="Fix", draft=True, diff_stats=stats,
                recorded_sha="1a2b3c",
            )
        ],
    )  # fmt: skip

    row = await SessionSubmodule.objects.aget(session_id=session.thread_id, repo_id="g/core")
    assert (row.ref, row.merge_request_iid, row.merge_request_title, row.merge_request_draft) == (
        "daiv/core", 12, "Fix", True,
    )  # fmt: skip
    assert row.merge_request_web_url == "https://git/g/core/-/merge_requests/12"
    assert row.diff_stats == {"lines_added": 2, "lines_removed": 1, "files_changed": 1}
    assert row.recorded_sha == "1a2b3c"


async def test_persist_submodule_state_writes_a_branch_pushed_without_a_merge_request():
    session = await _session_with_submodules("g/core")

    await apersist_submodule_state(session.thread_id, [_sub("g/core", published=True, current_ref="daiv/core")])

    assert (await SessionSubmodule.objects.aget(repo_id="g/core")).ref == "daiv/core"


async def test_persist_submodule_state_skips_a_failed_publish_and_never_clears_a_branch_or_merge_request():
    stored = {"ref": "daiv/core", "merge_request_iid": 12, "merge_request_title": "Kept", "recorded_sha": "old"}
    session = await _session_with_submodules("g/core", "g/fmt", **stored)

    await apersist_submodule_state(
        session.thread_id,
        [
            _sub("g/core", iid=13, branch="daiv/other", error="push rejected", recorded_sha="new"),
            _sub("g/fmt", published=False, current_ref=""),
        ],
    )

    for repo_id in ("g/core", "g/fmt"):
        row = await SessionSubmodule.objects.aget(repo_id=repo_id)
        assert (row.ref, row.merge_request_iid, row.merge_request_title, row.recorded_sha) == (
            "daiv/core", 12, "Kept", "old",
        )  # fmt: skip


async def test_persist_submodule_state_takes_only_a_pinned_submodules_recorded_commit():
    session = await _session_with_submodules("g/core")
    stats = MergeRequestDiffStats(lines_added=9)

    await apersist_submodule_state(
        session.thread_id,
        [_sub("g/core", published=False, current_ref="feat/x", diff_stats=stats, recorded_sha="merged")],
    )

    row = await SessionSubmodule.objects.aget(repo_id="g/core")
    assert (row.ref, row.merge_request_iid, row.diff_stats, row.recorded_sha) == ("", None, None, "merged")


async def test_extra_repositories_and_submodules_each_persist_only_their_own_entries():
    session = await _session_with_submodules("g/core")
    await SessionRepository.objects.acreate(session=session, position=1, repo_id="g/core")
    publishes = [_sub("g/core", iid=12, branch="daiv/core", published=True), _publish("g/core", current_ref="feat/x")]

    await apersist_extra_repo_state(session.thread_id, publishes[:1])
    await apersist_submodule_state(session.thread_id, publishes[1:])

    extra = await SessionRepository.objects.aget(repo_id="g/core")
    submodule = await SessionSubmodule.objects.aget(repo_id="g/core")
    assert (extra.ref, extra.merge_request_iid) == ("", None)
    assert (submodule.ref, submodule.merge_request_iid) == ("", None)
