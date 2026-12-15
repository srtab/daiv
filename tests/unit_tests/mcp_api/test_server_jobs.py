import json
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from django.utils import timezone

import pytest
from asgiref.sync import sync_to_async
from mcp_connectors.models import MCPServer
from sessions.models import Run, RunStatus, Session, SessionOrigin

from accounts.models import User
from codebase.authorization import assert_can_run
from codebase.conf import settings as codebase_settings
from codebase.models import RepositoryCatalog, ServiceAccountRepository
from tests.unit_tests.mcp_connectors.helpers import only_servers
from tests.unit_tests.sessions.conftest import make_task_result


async def _user(username):
    return await User.objects.acreate_user(username=username, email=f"{username}@e.com", password="x")  # noqa: S106


async def _session(user, *, repo_id="a/b", thread_id=None):
    return await Session.objects.acreate(
        thread_id=thread_id or str(uuid.uuid4()), origin=SessionOrigin.MCP_JOB, user=user, repo_id=repo_id
    )


async def _run(session, *, status=RunStatus.SUCCESSFUL, **kwargs):
    return await Run.objects.acreate(
        session=session,
        user=session.user,
        repo_id=session.repo_id,
        trigger_type=SessionOrigin.MCP_JOB,
        status=status,
        **kwargs,
    )


@pytest.fixture(autouse=True)
def _default_mcp_user(db):
    """Make ``get_current_user`` return a real authenticated user by default.

    Mirrors ``tests/unit_tests/mcp_api/test_server.py``'s fixture of the same name:
    tests that need a specific user (or an unauthenticated caller) patch the same
    target within their own ``with`` block, overriding this default for that scope.
    """
    user = User.objects.create_user(username="mcp_default_jobs", email="mcp_jobs@test.com", password="x")  # noqa: S106
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
        yield user


@pytest.mark.django_db(transaction=True)
async def test_list_jobs_returns_user_jobs_and_excludes_result_summary():
    from mcp_api.server import list_jobs

    user = await _user("lj1")
    sess = await _session(user)
    await _run(sess, status=RunStatus.SUCCESSFUL, result_summary="secret detail")
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
        data = await list_jobs()
    assert data["next_cursor"] is None
    assert len(data["jobs"]) == 1
    job = data["jobs"][0]
    assert job["repo_id"] == "a/b"
    assert job["status"] == "SUCCESSFUL"
    assert "result_summary" not in job


@pytest.mark.django_db(transaction=True)
async def test_list_jobs_truncates_and_caps():
    from mcp_api.server import list_jobs

    user = await _user("lj2")
    sess = await _session(user)
    for _ in range(3):
        await _run(sess)
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
        data = await list_jobs(limit=2)
    assert len(data["jobs"]) == 2
    assert data["next_cursor"] is not None


@pytest.mark.django_db(transaction=True)
async def test_list_jobs_cursor_paginates_without_overlap():
    """Walking pages via next_cursor covers every row exactly once, newest first."""
    from mcp_api.server import list_jobs

    user = await _user("lj_pg")
    now = timezone.now()
    sess = await _session(user)
    created = []
    for _ in range(5):
        created.append(await _run(sess))
    # Give each a distinct created_at so ordering is deterministic. created[0] gets the
    # latest timestamp (now - 0min), so created is already in newest-first order.
    for offset, run in enumerate(created):
        await Run.objects.filter(pk=run.pk).aupdate(created_at=now - timedelta(minutes=offset))
    expected = [str(r.id) for r in created]  # newest first

    seen: list[str] = []
    cursor = None
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
        for _ in range(10):  # generous upper bound; loop should break well before
            data = await list_jobs(limit=2, cursor=cursor)
            seen.extend(j["job_id"] for j in data["jobs"])
            cursor = data["next_cursor"]
            if cursor is None:
                break

    assert cursor is None
    assert seen == expected  # no gaps, no repeats, correct order


@pytest.mark.django_db(transaction=True)
async def test_list_jobs_cursor_tie_break_on_same_created_at():
    """Rows sharing an identical created_at (batch submit) must not be skipped or repeated."""
    from mcp_api.server import list_jobs

    user = await _user("lj_tie")
    same = timezone.now()
    sess = await _session(user)
    created = []
    for _ in range(4):
        created.append(await _run(sess))
    for run in created:
        await Run.objects.filter(pk=run.pk).aupdate(created_at=same)

    seen: list[str] = []
    cursor = None
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
        for _ in range(10):
            data = await list_jobs(limit=2, cursor=cursor)
            seen.extend(j["job_id"] for j in data["jobs"])
            cursor = data["next_cursor"]
            if cursor is None:
                break

    assert sorted(seen) == sorted(str(r.id) for r in created)
    assert len(seen) == len(set(seen))  # each row exactly once


@pytest.mark.django_db(transaction=True)
async def test_list_jobs_invalid_cursor_returns_error():
    from mcp_api.server import list_jobs

    user = await _user("lj_badc")
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
        data = await list_jobs(cursor="not-a-valid-cursor")
    assert "error" in data
    assert "cursor" in data["error"].lower()


@pytest.mark.django_db(transaction=True)
async def test_list_jobs_wrong_tool_or_bad_id_cursor_returns_invalid():
    """A decodable cursor whose id can't coerce to Run's UUID PK (e.g. a schedules
    cursor with an integer id, or plain junk) must be reported as "Invalid cursor." at decode
    time — not deferred to the ORM where the generic handler mislabels it as transient."""
    from mcp_api.server import _encode_cursor, list_jobs

    user = await _user("lj_xtool")
    bad = _encode_cursor({"c": timezone.now().isoformat(), "id": "5"})  # int id, as schedules emits
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
        data = await list_jobs(cursor=bad)
    assert data.get("error") == "Invalid cursor."


@pytest.mark.django_db(transaction=True)
async def test_list_jobs_unauthenticated_returns_error():
    from mcp_api.server import list_jobs

    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=None)):
        data = await list_jobs()
    assert "error" in data


@pytest.mark.django_db(transaction=True)
async def test_list_jobs_orders_newest_first():
    from mcp_api.server import list_jobs

    user = await _user("lj3")
    sess = await _session(user)
    older = await _run(sess)
    newer = await _run(sess)
    # created_at is auto_now_add, so nudge it explicitly to make ordering observable.
    now = timezone.now()
    await Run.objects.filter(pk=older.pk).aupdate(created_at=now - timedelta(hours=1))
    await Run.objects.filter(pk=newer.pk).aupdate(created_at=now)
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
        data = await list_jobs()
    assert [j["job_id"] for j in data["jobs"]] == [str(newer.id), str(older.id)]


@pytest.mark.django_db(transaction=True)
async def test_list_jobs_not_truncated_at_exact_limit():
    from mcp_api.server import list_jobs

    user = await _user("lj4")
    sess = await _session(user)
    for _ in range(2):
        await _run(sess)
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
        data = await list_jobs(limit=2)
    assert len(data["jobs"]) == 2
    assert data["next_cursor"] is None


@pytest.mark.django_db(transaction=True)
async def test_list_jobs_serializes_cost_and_tokens():
    from mcp_api.server import list_jobs

    user = await _user("lj5")
    sess = await _session(user)
    await _run(sess, status=RunStatus.SUCCESSFUL, cost_usd=Decimal("1.234567"), total_tokens=4242)
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
        data = await list_jobs()
    job = data["jobs"][0]
    # cost_usd is stringified (Decimal is not JSON-serializable); total_tokens stays an int.
    assert job["cost_usd"] == "1.234567"
    assert job["total_tokens"] == 4242


@pytest.mark.django_db(transaction=True)
async def test_list_jobs_status_filter():
    from mcp_api.server import list_jobs

    user = await _user("lj6")
    sess = await _session(user)
    await _run(sess, status=RunStatus.RUNNING)
    await _run(sess, status=RunStatus.SUCCESSFUL)
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
        data = await list_jobs(status=RunStatus.RUNNING)
    assert {j["status"] for j in data["jobs"]} == {"RUNNING"}


@pytest.mark.django_db(transaction=True)
async def test_list_jobs_db_error_returns_friendly_error():
    from mcp_api.server import list_jobs

    user = await _user("lj7")
    with (
        patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)),
        patch("mcp_api.server.alist_user_runs", new=AsyncMock(side_effect=RuntimeError("db down"))),
    ):
        data = await list_jobs()
    assert "error" in data
    assert "db down" not in data["error"]  # internal detail not leaked


@pytest.mark.django_db(transaction=True)
async def test_list_jobs_auth_exception_returns_error():
    from mcp_api.server import list_jobs

    with patch("mcp_api.server.get_current_user", new=AsyncMock(side_effect=RuntimeError("boom"))):
        data = await list_jobs()
    assert "error" in data


@pytest.mark.django_db(transaction=True)
async def test_submit_job_denied_repo_returns_error():
    from mcp_api.server import submit_job

    from codebase.authorization import RepositoryAccessDenied

    with patch("sessions.admission.assert_can_run", side_effect=RepositoryAccessDenied(["a/b"])):
        result = await submit_job(repos=[{"repo_id": "a/b", "ref": None}], prompt="x")

    assert json.loads(result)["error"] == "Repository not found or not accessible."


@pytest.mark.django_db(transaction=True)
async def test_submit_job_access_revoked_before_submit_returns_error():
    from mcp_api.server import submit_job

    from codebase.authorization import RepositoryAccessDenied

    with patch("sessions.admission.assert_can_run", side_effect=[None, RepositoryAccessDenied(["a/b"])]):
        result = await submit_job(repos=[{"repo_id": "a/b", "ref": None}], prompt="x")

    assert json.loads(result)["error"] == "Repository not found or not accessible."


@pytest.mark.django_db(transaction=True)
async def test_submit_job_rate_limited():
    from mcp_api.server import submit_job

    with patch("mcp_api.server._allow_job_submission", return_value=False):
        result = await submit_job(repos=[{"repo_id": "a/b", "ref": None}], prompt="x")

    assert "Rate limit" in json.loads(result)["error"]


@pytest.mark.django_db(transaction=True)
async def test_submit_job_forwards_references(_default_mcp_user):
    from mcp_api.server import submit_job
    from sessions.services import BatchSubmitResult

    from automation.agent.references import RefIn

    run = await _run(await _session(user=_default_mcp_user, repo_id="a/b"))

    with (
        patch("mcp_api.server._allow_job_submission", return_value=True),
        patch(
            "sessions.multi_repo.asubmit_batch_runs",
            new=AsyncMock(return_value=BatchSubmitResult(batch_id=uuid.uuid4(), outcomes=[run])),
        ) as submit,
    ):
        result = await submit_job(
            repos=[{"repo_id": "a/b", "ref": None}],
            prompt="x",
            references=[{"key": "DAIV-1V", "provider": "sentry", "url": "https://s.io/1", "relation": "closes"}],
        )

    assert "error" not in json.loads(result)
    assert submit.call_args.kwargs["references"] == [
        RefIn(key="DAIV-1V", provider="sentry", url="https://s.io/1", relation="closes")
    ]


@pytest.mark.django_db(transaction=True)
async def test_submit_job_gives_a_repository_its_own_prompt(_default_mcp_user):
    from mcp_api.server import submit_job
    from sessions.services import BatchSubmitResult

    run = await _run(await _session(user=_default_mcp_user, repo_id="a/b"))

    with (
        patch("mcp_api.server._allow_job_submission", return_value=True),
        patch(
            "sessions.multi_repo.asubmit_batch_runs",
            new=AsyncMock(return_value=BatchSubmitResult(batch_id=uuid.uuid4(), outcomes=[run])),
        ) as submit,
    ):
        await submit_job(repos=[{"repo_id": "a/b", "ref": None, "prompt": "only for a/b"}], prompt="batch")

    assert submit.call_args.kwargs["prompt"] == "batch"
    assert [(t.repo_id, t.prompt) for t in submit.call_args.kwargs["repos"]] == [("a/b", "only for a/b")]


@pytest.mark.django_db(transaction=True)
async def test_two_follow_ups_to_a_busy_session_share_its_next_run(_default_mcp_user):
    from mcp_api.server import submit_job

    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.MCP_JOB, user=_default_mcp_user, repo_id="a/b",
        ref="main", active_run_id="chat-run", last_active_at=timezone.now(),
    )  # fmt: skip

    with patch("mcp_api.server._allow_job_submission", return_value=True), patch("sessions.queue.run_job_task"):
        first, second = [
            json.loads(await submit_job(repos=[{"repo_id": "a/b", "ref": None}], prompt=p, thread_id=session.thread_id))
            for p in ("Bump it", "Also the lockfile")
        ]

    assert first["jobs"][0]["job_id"] == second["jobs"][0]["job_id"]
    assert first["jobs"][0]["status"] == "QUEUED"
    run = await Run.objects.aget(session=session)
    assert (run.trigger_type, run.status) == (SessionOrigin.MCP_JOB, RunStatus.QUEUED)


@pytest.mark.django_db(transaction=True)
async def test_submit_job_rejects_malformed_references():
    from mcp_api.server import submit_job

    result = await submit_job(repos=[{"repo_id": "a/b", "ref": None}], prompt="x", references=[{"key": ""}])

    assert "Invalid references" in json.loads(result)["error"]


@pytest.mark.django_db(transaction=True)
async def test_submit_job_rejects_too_many_references():
    from mcp_api.server import submit_job

    refs = [{"key": f"K-{i}"} for i in range(21)]
    result = await submit_job(repos=[{"repo_id": "a/b", "ref": None}], prompt="x", references=refs)

    assert "error" in json.loads(result)


_SHARED_REPOS = [{"repo_id": "g/app", "ref": None}, {"repo_id": "g/mod", "ref": None}]


def _shared_result(run):
    from sessions.services import BatchSubmitResult

    return BatchSubmitResult(batch_id=uuid.uuid4(), outcomes=[run], shared=True)


@pytest.mark.django_db(transaction=True)
async def test_shared_session_returns_one_job_on_the_main_repo(_default_mcp_user):
    from mcp_api.server import submit_job

    run = await _run(await _session(user=_default_mcp_user, repo_id="g/app"))
    with (
        patch("mcp_api.server._allow_job_submission", return_value=True),
        patch(
            "sessions.multi_repo._asubmit_shared_session_run", new=AsyncMock(return_value=_shared_result(run))
        ) as shared,
    ):
        result = await submit_job(repos=_SHARED_REPOS, prompt="x", shared_session=True)

    assert [j["repo_id"] for j in json.loads(result)["jobs"]] == ["g/app"]
    assert [t.repo_id for t in shared.call_args.kwargs["repos"]] == ["g/app", "g/mod"]


@pytest.mark.django_db(transaction=True)
async def test_shared_session_errors_are_returned(_default_mcp_user):
    from mcp_api.server import submit_job
    from sessions.multi_repo import SharedSessionError

    with (
        patch("mcp_api.server._allow_job_submission", return_value=True),
        patch(
            "sessions.multi_repo._asubmit_shared_session_run", new=AsyncMock(side_effect=SharedSessionError("too many"))
        ),
    ):
        result = await submit_job(repos=_SHARED_REPOS, prompt="x", shared_session=True)

    assert json.loads(result) == {"error": "too many"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "repos",
    [[{"repo_id": f"g/r{i}", "ref": None} for i in range(6)], [{"repo_id": "g/app"}, {"repo_id": "g/app"}]],
    ids=["too-many", "duplicate"],
)
async def test_a_bad_shared_session_list_is_refused_before_admission(_default_mcp_user, repos):
    from mcp_api.server import submit_job

    with patch("mcp_api.server._allow_job_submission", return_value=True), patch("sessions.multi_repo.aadmit") as admit:
        result = await submit_job(repos=repos, prompt="x", shared_session=True)

    assert "error" in json.loads(result)
    admit.assert_not_called()


@pytest.mark.django_db(transaction=True)
async def test_continuing_a_multi_repo_thread_needs_no_flag(_default_mcp_user):
    from mcp_api.server import submit_job

    session = await _session(user=_default_mcp_user, repo_id="g/app")
    run = await _run(session)
    with (
        patch("mcp_api.server._allow_job_submission", return_value=True),
        patch("sessions.multi_repo.ais_multi_repo", new=AsyncMock(return_value=True)),
        patch(
            "sessions.multi_repo._asubmit_shared_session_run", new=AsyncMock(return_value=_shared_result(run))
        ) as shared,
        patch("sessions.multi_repo.asubmit_batch_runs") as batch,
    ):
        result = await submit_job(repos=[{"repo_id": "g/app", "ref": None}], prompt="x", thread_id=session.thread_id)

    assert "error" not in json.loads(result)
    assert shared.call_args.kwargs["thread_id"] == session.thread_id
    batch.assert_not_called()


@pytest.mark.django_db(transaction=True)
async def test_a_failed_continuation_of_a_multi_repo_thread_is_reported_as_failed(_default_mcp_user):
    from mcp_api.server import submit_job
    from sessions.models import SessionRepository

    session = await _session(user=_default_mcp_user, repo_id="g/app")
    await Session.objects.filter(pk=session.pk).aupdate(ref="daiv/fix-1")
    await SessionRepository.objects.acreate(session=session, position=1, repo_id="g/mod")

    with patch("mcp_api.server._allow_job_submission", return_value=True), patch("sessions.queue.run_job_task") as task:
        task.aenqueue = AsyncMock(side_effect=RuntimeError("down"))
        result = await submit_job(repos=[{"repo_id": "g/app", "ref": None}], prompt="x", thread_id=session.thread_id)

    data = json.loads(result)
    assert data["jobs"] == []
    assert [(f["repo_id"], f["ref"]) for f in data["failed"]] == [("g/app", "")]
    assert data["failed"][0]["error"] == "FollowUpNotStarted: not_started"


@pytest.mark.django_db(transaction=True)
async def test_batch_path_unchanged_without_flag(_default_mcp_user):
    from mcp_api.server import submit_job
    from sessions.services import BatchSubmitResult

    session = await _session(user=_default_mcp_user, repo_id="g/app")
    runs = [await _run(session), await _run(session)]
    with (
        patch("mcp_api.server._allow_job_submission", return_value=True),
        patch(
            "sessions.multi_repo.asubmit_batch_runs",
            new=AsyncMock(return_value=BatchSubmitResult(batch_id=uuid.uuid4(), outcomes=runs)),
        ),
        patch("sessions.multi_repo._asubmit_shared_session_run") as shared,
    ):
        result = await submit_job(repos=_SHARED_REPOS, prompt="x")

    assert len(json.loads(result)["jobs"]) == 2
    shared.assert_not_called()


def test_the_submit_job_description_advertises_every_special_provider():
    """``RefProvider`` owns the vocabulary, but the tool description spells it out in prose for the
    model. A member added to the enum and not here is silently never advertised.
    """
    import typing

    from mcp_api.server import MAX_REFS_PER_SUBMISSION, submit_job

    from automation.agent.references import RefProvider

    hints = typing.get_type_hints(submit_job, include_extras=True)
    description = typing.get_args(hints["references"])[1].description

    assert str(MAX_REFS_PER_SUBMISSION) in description
    for provider in RefProvider:
        if provider is not RefProvider.GENERIC:
            assert provider.value in description, f"{provider.value} is not advertised to the model"


@pytest.mark.django_db(transaction=True)
async def test_job_status_lists_every_mr_and_error(_default_mcp_user):
    from mcp_api.server import get_job_status

    run = await _run(
        await _session(_default_mcp_user),
        status=RunStatus.SUCCESSFUL,
        merge_request_web_url="https://git/a/b/-/merge_requests/1",
        merge_requests=[
            {"repo_id": "a/b", "merge_request_iid": 1, "web_url": "https://git/a/b/-/merge_requests/1"},
            {"repo_id": "g/mod", "merge_request_iid": 7, "web_url": "https://git/g/mod/-/merge_requests/7"},
        ],
        publish_errors=[{"repo_id": "g/lib", "error": "boom"}],
    )

    data = json.loads(await get_job_status(job_id=str(run.id)))

    assert data["merge_requests"] == [
        {"repo_id": "a/b", "url": "https://git/a/b/-/merge_requests/1"},
        {"repo_id": "g/mod", "url": "https://git/g/mod/-/merge_requests/7"},
    ]
    assert data["publish_errors"] == [{"repo_id": "g/lib", "error": "boom"}]


@pytest.mark.django_db(transaction=True)
async def test_a_job_that_did_not_start_says_why(_default_mcp_user):
    from mcp_api.server import get_job_status
    from sessions.inbox.merge_request_jobs import NOT_STARTED_CLOSED

    run = await _run(await _session(_default_mcp_user), status=RunStatus.FAILED, error_message=NOT_STARTED_CLOSED)

    data = json.loads(await get_job_status(job_id=str(run.id)))

    assert data["error"] == NOT_STARTED_CLOSED


@pytest.mark.django_db(transaction=True)
async def test_job_status_legacy_run_lists_its_single_mr(_default_mcp_user):
    from mcp_api.server import get_job_status

    run = await _run(
        await _session(_default_mcp_user),
        status=RunStatus.SUCCESSFUL,
        merge_request_web_url="https://git/a/b/-/merge_requests/3",
    )

    data = json.loads(await get_job_status(job_id=str(run.id)))

    assert data["merge_requests"] == [{"repo_id": "a/b", "url": "https://git/a/b/-/merge_requests/3"}]
    assert data["publish_errors"] == []


@pytest.mark.django_db(transaction=True)
async def test_submit_job_forwards_resolved_mcp_overrides(_default_mcp_user):
    from mcp_api.server import submit_job
    from sessions.services import BatchSubmitResult

    await sync_to_async(only_servers)(("grafana", MCPServer.Status.ON_DEMAND))
    run = await _run(await _session(user=_default_mcp_user, repo_id="a/b"))

    with (
        patch("mcp_api.server._allow_job_submission", return_value=True),
        patch(
            "sessions.multi_repo.asubmit_batch_runs",
            new=AsyncMock(return_value=BatchSubmitResult(batch_id=uuid.uuid4(), outcomes=[run])),
        ) as submit,
    ):
        await submit_job(repos=[{"repo_id": "a/b", "ref": None}], prompt="x", mcp_overrides={"grafana": True})

    assert submit.call_args.kwargs["mcp_overrides"] == {"grafana": "on"}


@pytest.mark.django_db(transaction=True)
async def test_get_job_failed_by_a_provider_says_why(_default_mcp_user):
    from mcp_api.server import get_job_status

    from core.provider_failures import failure_message

    run = await _run(
        await _session(_default_mcp_user),
        status=RunStatus.FAILED,
        failure_kind="out_of_credits",
        failure_provider="openrouter",
    )

    data = json.loads(await get_job_status(job_id=str(run.id)))

    assert data["error"] == failure_message("out_of_credits", "openrouter")


@pytest.mark.django_db(transaction=True)
async def test_get_job_failed_otherwise_keeps_the_generic_error(_default_mcp_user):
    from mcp_api.server import get_job_status

    run = await _run(await _session(_default_mcp_user), status=RunStatus.FAILED)

    assert json.loads(await get_job_status(job_id=str(run.id)))["error"] == "Job execution failed."


@pytest.mark.parametrize(
    "entry",
    [
        {"repo_id": "a/b", "merge_request": 7, "ref": "main"},
        {"repo_id": "a/b", "merge_request": 7, "prompt": "only here"},
        {"repo_id": "a/b", "merge_request": 0},
    ],
    ids=["with-ref", "with-prompt", "not-positive"],
)
def test_a_merge_request_target_with_a_ref_or_its_own_prompt_is_refused(entry):
    from mcp_api.server import RepoSubmitSpec
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        RepoSubmitSpec(**entry)


@pytest.mark.django_db(transaction=True)
async def test_a_merge_request_target_in_a_shared_session_is_refused():
    from mcp_api.server import submit_job

    with patch("mcp_api.server._allow_job_submission", return_value=True):
        result = await submit_job(repos=[{"repo_id": "a/b", "merge_request": 7}], prompt="x", shared_session=True)

    assert json.loads(result)["error"] == "A merge request target can't be combined with shared_session or thread_id."


@pytest.mark.django_db(transaction=True)
async def test_a_merge_request_target_runs_as_an_mcp_job_in_the_merge_requests_session(mock_repo_client):
    from mcp_api.server import submit_job
    from sessions.ids import compute_thread_id

    from codebase.base import MergeRequest, Scope
    from codebase.base import User as PlatformUser

    mock_repo_client.get_merge_request.return_value = MergeRequest(
        repo_id="a/b", merge_request_id=7, source_branch="feat", target_branch="main", title="F", description="",
        author=PlatformUser(id=1, username="author"),
    )  # fmt: skip

    with (
        patch("mcp_api.server._allow_job_submission", return_value=True),
        patch("sessions.merge_request_runs.starter.resolve_env_for_run", new=AsyncMock(return_value=None)),
        patch("sessions.merge_request_runs.service.address_merge_request_task") as task,
    ):
        task.get_or_enqueue.return_value = (await sync_to_async(make_task_result)(status="READY"), True)
        result = await submit_job(repos=[{"repo_id": "a/b", "merge_request": 7}], prompt="/code-review")

    [job] = json.loads(result)["jobs"]
    run = await Run.objects.aget(pk=job["job_id"])
    assert (run.trigger_type, run.merge_request_iid, run.session_id) == (
        SessionOrigin.MCP_JOB, 7, compute_thread_id(repo_slug="a/b", scope=Scope.MERGE_REQUEST, entity_iid=7),
    )  # fmt: skip
    assert task.get_or_enqueue.call_args.kwargs["request_key"].startswith("job:")


@pytest.mark.django_db(transaction=True)
class TestServiceAccountSubmitJob:
    async def _listed(self, account, slug: str) -> None:
        await RepositoryCatalog.objects.acreate(
            provider=codebase_settings.CLIENT.value, slug=slug, synced_at=timezone.now()
        )
        await ServiceAccountRepository.objects.acreate(
            service_account=account, provider=codebase_settings.CLIENT.value, repo_id=slug
        )

    async def test_an_unlisted_repository_is_not_found(self, service_account):
        from mcp_api.server import submit_job

        await self._listed(service_account, "acme/web-shop")
        await RepositoryCatalog.objects.acreate(
            provider=codebase_settings.CLIENT.value, slug="acme/infra", synced_at=timezone.now()
        )

        with (
            patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=service_account)),
            patch("sessions.admission.assert_can_run", new=assert_can_run),
        ):
            result = await submit_job(repos=[{"repo_id": "acme/infra", "ref": None}], prompt="x")

        assert json.loads(result) == {"error": "Repository not found or not accessible."}

    async def test_a_listed_repository_runs_as_the_service_account(self, service_account):
        from mcp_api.server import submit_job

        await self._listed(service_account, "acme/web-shop")

        with (
            patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=service_account)),
            patch("sessions.admission.assert_can_run", new=assert_can_run),
            patch("sessions.queue.run_job_task") as task,
        ):
            task.aenqueue = AsyncMock(return_value=await sync_to_async(make_task_result)(status="READY"))
            result = json.loads(await submit_job(repos=[{"repo_id": "acme/web-shop", "ref": None}], prompt="x"))

        run = await Run.objects.select_related("session").aget(pk=result["jobs"][0]["job_id"])
        assert (run.user_id, run.session.user_id) == (service_account.pk, service_account.pk)

    @pytest.mark.usefixtures("model_providers")
    async def test_its_default_model_fills_a_new_job_and_an_unusable_one_refuses_it(self, service_account):
        from mcp_api.server import submit_job

        await self._listed(service_account, "acme/web-shop")
        sonnet = "openrouter:anthropic/claude-sonnet-5.5"
        results = []
        for model in (sonnet, "off:model-x"):
            service_account.default_agent_model, service_account.default_agent_thinking_level = model, "high"
            await service_account.asave(update_fields=["default_agent_model", "default_agent_thinking_level"])
            with (
                patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=service_account)),
                patch("sessions.admission.assert_can_run", new=assert_can_run),
                patch("sessions.queue.run_job_task") as task,
            ):
                task.aenqueue = AsyncMock(return_value=await sync_to_async(make_task_result)(status="READY"))
                results.append(
                    json.loads(await submit_job(repos=[{"repo_id": "acme/web-shop", "ref": None}], prompt="x"))
                )

        run = await Run.objects.select_related("session").aget(pk=results[0]["jobs"][0]["job_id"])
        assert (run.session.agent_model, run.session.agent_thinking_level) == (sonnet, "high")
        assert results[1] == {
            "error": "RT's default model, off:model-x, can't be used now, and the job names no agent_model. Pass "
            "agent_model, or ask an admin to pick another default model on RT's page."
        }
        assert await Run.objects.acount() == 1

    async def test_list_jobs_leaves_out_an_admins_run_in_its_session(self, service_account, admin_user):
        from mcp_api.server import list_jobs

        session = await _session(service_account, repo_id="acme/web-shop")
        own = await _run(session)
        await Run.objects.acreate(
            session=session, user=admin_user, repo_id=session.repo_id, trigger_type=SessionOrigin.CHAT
        )

        with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=service_account)):
            data = await list_jobs()

        assert [job["job_id"] for job in data["jobs"]] == [str(own.pk)]
