import json
import uuid
from datetime import UTC, datetime
from unittest.mock import ANY, AsyncMock, MagicMock, patch

from django.utils import timezone

import pytest
from mcp_api.server import (
    DEFAULT_LIST_LIMIT,
    _batch_response,
    _decode_repo_cursor,
    _encode_cursor,
    get_job_status,
    list_repositories,
    submit_job,
)
from sessions.models import Run, RunStatus, Session, SessionOrigin

from tests.unit_tests.conftest import SAMPLE_QUESTION_PAYLOAD
from tests.unit_tests.sessions.conftest import (
    FakeRun,
    amake_job_session,
    fake_acreate_run,
    make_artifact,
    make_task_result,
)
from tests.unit_tests.translation_stub import catalog, shipped
from tests.unit_tests.webhooks.conftest import make_db_task_result


def _mock_task():
    m = MagicMock()
    m.id = str(uuid.uuid4())
    return m


def _patch_acreate():
    # Patch acreate_run and silence the post-create title task enqueue so
    # tests don't depend on the queue backend.
    acreate_patch = patch("sessions.services.acreate_run", new_callable=AsyncMock, side_effect=fake_acreate_run)
    title_patch = patch("sessions.services.generate_batch_title_task")

    class _Combined:
        def __enter__(self):
            mock_create = acreate_patch.__enter__()
            mock_title = title_patch.__enter__()
            mock_title.aenqueue = AsyncMock(return_value=None)
            return mock_create

        def __exit__(self, exc_type, exc, tb):
            title_patch.__exit__(exc_type, exc, tb)
            return acreate_patch.__exit__(exc_type, exc, tb)

    return _Combined()


@pytest.fixture(autouse=True)
def _default_mcp_user(db):
    """Make ``get_current_user`` return a real authenticated user by default.

    ``submit_job`` and ``get_job_status`` reject ``mcp_user=None`` (defense in depth
    around the OAuth-bearer path) and downstream ORM filters require a real PK.
    Tests that explicitly test cross-user or unauthenticated paths patch the same
    name within their own ``with`` block, overriding this default.
    """
    from accounts.models import User

    user = User.objects.create_user(username="mcp_default", email="mcp@test.com", password="x")  # noqa: S106
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
        yield user


@pytest.mark.django_db(transaction=True)
async def test_submit_job_single_repo_returns_batch_response():
    with patch("sessions.queue.run_job_task") as mock_task, _patch_acreate():
        mock_task.aenqueue = AsyncMock(return_value=_mock_task())
        result = await submit_job(repos=[{"repo_id": "group/project", "ref": None}], prompt="Fix the bug")

    data = json.loads(result)
    assert "batch_id" in data
    assert len(data["jobs"]) == 1
    assert data["jobs"][0]["repo_id"] == "group/project"
    assert data["jobs"][0]["ref"] is None
    assert data["failed"] == []


@pytest.mark.django_db(transaction=True)
async def test_submit_job_multi_repo_enqueues_each():
    tasks = [_mock_task() for _ in range(3)]
    call_log = []

    async def _aenqueue(**kwargs):
        call_log.append(kwargs)
        return tasks[len(call_log) - 1]

    with patch("sessions.queue.run_job_task") as mock_task, _patch_acreate():
        mock_task.aenqueue = _aenqueue
        result = await submit_job(
            repos=[{"repo_id": "o/a", "ref": None}, {"repo_id": "o/b", "ref": "dev"}, {"repo_id": "o/c", "ref": ""}],
            prompt="p",
        )

    data = json.loads(result)
    assert len(data["jobs"]) == 3
    assert {j["repo_id"] for j in data["jobs"]} == {"o/a", "o/b", "o/c"}
    refs = [c["ref"] for c in call_log]
    assert None in refs and "dev" in refs


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("runs_end_unannounced")
async def test_submit_job_reports_partial_failure():
    task_id = await make_db_task_result()

    async def _flaky(**kwargs):
        if kwargs["repo_id"] == "o/b":
            raise RuntimeError("boom")
        return MagicMock(id=task_id)

    with patch("sessions.queue.run_job_task") as mock_task:
        mock_task.aenqueue = _flaky
        result = await submit_job(repos=[{"repo_id": "o/a", "ref": None}, {"repo_id": "o/b", "ref": None}], prompt="p")

    data = json.loads(result)
    assert [job["repo_id"] for job in data["jobs"]] == ["o/a"]
    assert [(f["repo_id"], f["error"]) for f in data["failed"]] == [("o/b", "enqueue_failed: RuntimeError: boom")]


@pytest.mark.django_db(transaction=True)
async def test_submit_job_passes_ref():
    with patch("sessions.queue.run_job_task") as mock_task, _patch_acreate():
        mock_task.aenqueue = AsyncMock(return_value=_mock_task())
        await submit_job(repos=[{"repo_id": "group/project", "ref": "feature-branch"}], prompt="Fix the bug")
        mock_task.aenqueue.assert_called_once()
        kwargs = mock_task.aenqueue.call_args.kwargs
        assert kwargs["repo_id"] == "group/project"
        assert kwargs["prompt"] == "Fix the bug"
        assert kwargs["ref"] == "feature-branch"
        assert kwargs["agent_model"] is None
        assert kwargs["agent_thinking_level"] is None
        assert "use_max" not in kwargs
        assert kwargs["thread_id"]


@pytest.fixture
def openrouter_provider(db):
    from core.models import Provider, ProviderType

    Provider.objects.filter(slug="openrouter").delete()
    return Provider.objects.create(
        slug="openrouter", provider_type=ProviderType.OPENROUTER, api_key="sk-test", is_enabled=True
    )


@pytest.mark.django_db(transaction=True)
async def test_submit_job_rejects_unknown_provider():
    with _patch_acreate():
        payload = await submit_job(
            repos=[{"repo_id": "group/project", "ref": None}], prompt="Fix it", agent_model="bogus:nope"
        )
    body = json.loads(payload)
    assert "Unknown provider prefix" in body["error"]


@pytest.mark.django_db(transaction=True)
async def test_submit_job_rejects_when_no_model_and_no_system_default(monkeypatch):
    """The Auto fallback is gone: when the caller omits ``agent_model`` AND the admin
    hasn't configured a system default, the MCP tool refuses at submit time instead
    of letting the run reach the agent kickoff and explode with ``AgentConfigurationError``."""
    from core.site_settings import site_settings

    monkeypatch.setattr(site_settings, "agent_model_name", "")
    with _patch_acreate():
        payload = await submit_job(repos=[{"repo_id": "group/project", "ref": None}], prompt="Fix it")
    body = json.loads(payload)
    assert "system default" in body["error"].lower()


@pytest.mark.django_db(transaction=True)
async def test_submit_job_rejects_invalid_thinking_level(openrouter_provider):
    """The MCP tool's direct (in-process) call path bypasses MCPServer's protocol-layer
    Pydantic validation, so the explicit ``validate_agent_override`` call inside the
    tool must catch out-of-enum thinking levels."""
    with _patch_acreate():
        payload = await submit_job(
            repos=[{"repo_id": "group/project", "ref": None}],
            prompt="Fix it",
            agent_model="openrouter:anthropic/claude-haiku-4.5",
            agent_thinking_level="extreme",  # ty: ignore[invalid-argument-type]
        )
    body = json.loads(payload)
    assert "thinking level" in body["error"].lower()


@pytest.mark.django_db(transaction=True)
async def test_submit_job_forwards_agent_override(openrouter_provider):
    with patch("sessions.queue.run_job_task") as mock_task, _patch_acreate() as mock_create:
        mock_task.aenqueue = AsyncMock(return_value=_mock_task())
        await submit_job(
            repos=[{"repo_id": "group/project", "ref": None}],
            prompt="Fix the bug",
            agent_model="openrouter:anthropic/claude-haiku-4.5",
            agent_thinking_level="low",
        )

    assert mock_create.await_args.kwargs["agent_model"] == "openrouter:anthropic/claude-haiku-4.5"
    assert mock_create.await_args.kwargs["agent_thinking_level"] == "low"
    enqueue_kwargs = mock_task.aenqueue.call_args.kwargs
    assert enqueue_kwargs["agent_model"] == "openrouter:anthropic/claude-haiku-4.5"
    assert enqueue_kwargs["agent_thinking_level"] == "low"


def _capture_asubmit_batch_runs(captured: dict):
    """Patch ``sessions.multi_repo.asubmit_batch_runs`` to record kwargs and return one run."""
    from sessions.services import BatchSubmitResult

    async def _fake(**kwargs):
        captured.update(kwargs)
        return BatchSubmitResult(batch_id=uuid.uuid4(), outcomes=[FakeRun(task_result_id=None)])

    return patch("sessions.multi_repo.asubmit_batch_runs", side_effect=_fake)


@pytest.mark.django_db(transaction=True)
async def test_submit_job_forwards_muted_at_batch_boundary():
    """MCP submit tool forwards ``muted`` to asubmit_batch_runs."""
    captured: dict = {}
    with _capture_asubmit_batch_runs(captured):
        await submit_job(repos=[{"repo_id": "group/project", "ref": None}], prompt="p", muted=True)

    assert captured.get("muted") is True


@pytest.mark.django_db(transaction=True)
async def test_submit_job_strips_slashes_around_the_repo_id():
    captured: dict = {}
    with _capture_asubmit_batch_runs(captured):
        await submit_job(repos=[{"repo_id": "/group/project/", "ref": None}], prompt="p")

    assert [target.repo_id for target in captured["repos"]] == ["group/project"]


@pytest.mark.django_db(transaction=True)
async def test_submit_job_forwards_muted_to_runs():
    """End-to-end: MCP submit tool threads ``muted`` through asubmit_batch_runs into ``acreate_run``."""
    with patch("sessions.queue.run_job_task") as mock_task, _patch_acreate() as mock_create:
        mock_task.aenqueue = AsyncMock(return_value=_mock_task())
        await submit_job(repos=[{"repo_id": "group/project", "ref": None}], prompt="p", muted=True)

    assert mock_create.await_args.kwargs["muted"] is True


@pytest.mark.django_db(transaction=True)
async def test_submit_job_muted_defaults_to_false():
    """Omitting ``muted`` defaults to False."""
    with patch("sessions.queue.run_job_task") as mock_task, _patch_acreate() as mock_create:
        mock_task.aenqueue = AsyncMock(return_value=_mock_task())
        await submit_job(repos=[{"repo_id": "group/project", "ref": None}], prompt="p")

    assert mock_create.await_args.kwargs["muted"] is False


@pytest.mark.django_db(transaction=True)
async def test_submit_job_all_fail():
    """When every enqueue fails, no jobs in response, all entries in failed."""
    with patch("sessions.queue.run_job_task") as mock_task:
        mock_task.aenqueue = AsyncMock(side_effect=Exception("DB down"))
        result = await submit_job(repos=[{"repo_id": "group/project", "ref": None}], prompt="Fix the bug")

    data = json.loads(result)
    assert data["jobs"] == []
    assert len(data["failed"]) == 1
    assert "group/project" in data["failed"][0]["repo_id"]


@pytest.mark.django_db(transaction=True)
async def test_submit_job_empty_repos_returns_error_json():
    result = await submit_job(repos=[], prompt="p")
    data = json.loads(result)
    assert "error" in data
    assert "At least one repository" in data["error"]


def _repos(count: int) -> list[dict]:
    return [{"repo_id": f"o/r{i}", "ref": None} for i in range(count)]


@pytest.mark.django_db(transaction=True)
async def test_submit_job_oversized_batch_returns_error_json():
    result = await submit_job(repos=_repos(101), prompt="p")
    data = json.loads(result)
    assert data == {"error": "At most 100 repositories allowed per submission."}


@pytest.mark.django_db(transaction=True)
async def test_submit_job_oversized_batch_error_reads_in_the_reader_language():
    with catalog(shipped("agent_sessions"), code="pt"):
        result = await submit_job(repos=_repos(101), prompt="p")

    assert json.loads(result) == {"error": "São permitidos no máximo 100 repositórios por submissão."}


@pytest.mark.django_db(transaction=True)
async def test_submit_job_over_the_hand_off_limit_returns_an_error_naming_it(monkeypatch):
    monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", "3")

    with patch("sessions.multi_repo.aadmit") as admit:
        result = await submit_job(repos=_repos(4), prompt="p")

    assert json.loads(result) == {"error": "At most 3 repositories allowed per submission."}
    admit.assert_not_called()
    assert await Run.objects.acount() == 0


@pytest.mark.django_db(transaction=True)
async def test_submit_job_takes_more_than_twenty_under_a_raised_limit(monkeypatch):
    monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", "50")

    with patch("sessions.queue.run_job_task") as mock_task, _patch_acreate():
        mock_task.aenqueue = AsyncMock(side_effect=lambda **kwargs: _mock_task())
        result = await submit_job(repos=_repos(50), prompt="p")

    assert len(json.loads(result)["jobs"]) == 50


@pytest.mark.django_db(transaction=True)
async def test_submit_job_wait_success():
    mock_result = MagicMock()
    mock_result.id = str(uuid.uuid4())

    now = datetime.now(UTC)
    created_runs: list[FakeRun] = []

    async def _capture_acreate(**kwargs):
        run = FakeRun(task_result_id=kwargs["task_result_id"])
        created_runs.append(run)
        return run

    class _AsyncRows:
        def __init__(self, rows):
            self._rows = rows

        def __aiter__(self):
            return self._aiter()

        async def _aiter(self):
            for r in self._rows:
                yield r

    with (
        patch("sessions.queue.run_job_task") as mock_task,
        patch("sessions.services.acreate_run", new_callable=AsyncMock, side_effect=_capture_acreate),
        patch("sessions.services.generate_batch_title_task") as mock_title,
        patch("mcp_api.server.Run") as mock_model,
        patch("mcp_api.server.asyncio.sleep", new_callable=AsyncMock),
    ):
        mock_task.aenqueue = AsyncMock(return_value=mock_result)
        mock_task.module_path = "sessions.executor.tasks.run_job_task"
        mock_title.aenqueue = AsyncMock(return_value=None)

        # We need to capture the run ID after submit to build the finished mock.
        # Use a filter side effect that builds the row from the captured run.
        def _make_filter(**kwargs):
            if not created_runs:
                return _AsyncRows([])
            finished = MagicMock()
            finished.id = created_runs[0].id
            finished.status = RunStatus.SUCCESSFUL
            finished.response_text = "All done"
            finished.merge_request_web_url = ""
            finished.session_id = None
            finished.created_at = now
            finished.started_at = now
            finished.finished_at = now
            finished.question = None
            finished.merge_request_links.return_value = []
            finished.primary_merge_request_url.return_value = None
            finished.publish_errors = []
            return _AsyncRows([finished])

        mock_model.objects.filter = MagicMock(side_effect=lambda **kw: _make_filter(**kw))

        result = await submit_job(repos=[{"repo_id": "group/project", "ref": None}], prompt="Fix the bug", wait=True)

    data = json.loads(result)
    assert "batch_id" in data
    assert len(data["statuses"]) == 1
    assert data["statuses"][0]["status"] == "SUCCESSFUL"
    assert data["statuses"][0]["result"] == "All done"


@pytest.mark.django_db(transaction=True)
async def test_submit_job_wait_running_when_never_terminal():
    """When the batch poll times out without terminal results, statuses surface as RUNNING.

    RUNNING is the closest valid Run status; PENDING is not in the documented enum.
    """
    mock_result = MagicMock()
    mock_result.id = str(uuid.uuid4())

    class _EmptyAsyncRows:
        def __aiter__(self):
            return self._aiter()

        async def _aiter(self):
            if False:
                yield None  # never yields

    with (
        patch("sessions.queue.run_job_task") as mock_task,
        patch("mcp_api.server.Run") as mock_model,
        _patch_acreate(),
        patch("mcp_api.server.asyncio.sleep", new_callable=AsyncMock),
        patch("mcp_api.server.MAX_POLL_DURATION", 4.0),
        patch("mcp_api.server.POLL_INTERVAL", 2.0),
    ):
        mock_task.aenqueue = AsyncMock(return_value=mock_result)
        mock_task.module_path = "sessions.executor.tasks.run_job_task"
        mock_model.objects.filter = MagicMock(return_value=_EmptyAsyncRows())

        result = await submit_job(repos=[{"repo_id": "group/project", "ref": None}], prompt="Fix the bug", wait=True)

    data = json.loads(result)
    assert data["statuses"][0]["status"] == "RUNNING"


@pytest.mark.django_db(transaction=True)
async def test_submit_job_batch_poll_filters_by_authenticated_user(_default_mcp_user):
    """The batch poll must scope its Run lookup by ``user=mcp_user`` to prevent
    cross-user reads. Asserts the call construction (not just behavior) so a refactor
    that drops the kwarg fails immediately."""
    from mcp_api.server import _poll_batch_until_complete

    captured: list[dict] = []

    class _EmptyAsyncRows:
        def __aiter__(self):
            return self._aiter()

        async def _aiter(self):
            if False:
                yield None

    def _capture_filter(**kwargs):
        captured.append(kwargs)
        return _EmptyAsyncRows()

    job_id = str(uuid.uuid4())
    with (
        patch("mcp_api.server.Run") as mock_model,
        patch("mcp_api.server.asyncio.sleep", new_callable=AsyncMock),
        patch("mcp_api.server.MAX_POLL_DURATION", 2.0),
        patch("mcp_api.server.POLL_INTERVAL", 2.0),
    ):
        mock_model.objects.filter = MagicMock(side_effect=_capture_filter)
        await _poll_batch_until_complete(
            "batch-1", [job_id], {"jobs": [{"job_id": job_id}], "failed": []}, _default_mcp_user
        )

    assert captured, "poll loop never called filter()"
    assert captured[0].get("user") is _default_mcp_user, (
        f"poll filter must be scoped by user=mcp_user; got kwargs={captured[0]!r}"
    )


@pytest.mark.django_db(transaction=True)
async def test_get_job_status_not_found():
    caller = MagicMock(pk=1)

    class _DoesNotExistError(Exception):
        pass

    with (
        patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=caller)),
        patch("mcp_api.server.Run") as mock_model,
    ):
        mock_model.DoesNotExist = _DoesNotExistError
        mock_model.objects.aget = AsyncMock(side_effect=_DoesNotExistError)
        result = await get_job_status(job_id=str(uuid.uuid4()))
    data = json.loads(result)
    assert data["error"] == "Job not found."


async def test_get_job_status_invalid_uuid():
    caller = MagicMock(pk=1)
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=caller)):
        result = await get_job_status(job_id="not-a-uuid")
    data = json.loads(result)
    assert data["error"] == "Invalid job_id format."


@pytest.mark.django_db(transaction=True)
async def test_get_job_status_wait_already_complete():
    """When wait=True but the job is already complete, return immediately."""
    job_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    mock_run = MagicMock()
    mock_run.id = uuid.UUID(job_id)
    mock_run.status = RunStatus.SUCCESSFUL
    mock_run.response_text = "Done"
    mock_run.merge_request_web_url = ""
    mock_run.session_id = None
    mock_run.created_at = now
    mock_run.started_at = now
    mock_run.finished_at = now
    mock_run.question = None
    mock_run.merge_request_links.return_value = []
    mock_run.primary_merge_request_url.return_value = None
    mock_run.publish_errors = []

    caller = MagicMock(pk=1)
    with (
        patch("mcp_api.server.Run") as mock_model,
        patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=caller)),
    ):
        mock_model.objects.aget = AsyncMock(return_value=mock_run)
        mock_model.DoesNotExist = Exception

        result = await get_job_status(job_id=job_id, wait=True)

    data = json.loads(result)
    assert data["status"] == "SUCCESSFUL"
    assert data["result"] == "Done"
    # Should not have polled — only the initial fetch
    assert mock_model.objects.aget.call_count == 1


@pytest.mark.django_db(transaction=True)
async def test_get_job_status_wait_polls_until_complete():
    """When wait=True and the job is still running, poll until complete."""
    job_id = str(uuid.uuid4())
    now = datetime.now(UTC)

    running_result = MagicMock()
    running_result.id = uuid.UUID(job_id)
    running_result.status = RunStatus.RUNNING

    finished_result = MagicMock()
    finished_result.id = uuid.UUID(job_id)
    finished_result.status = RunStatus.SUCCESSFUL
    finished_result.response_text = "Done"
    finished_result.merge_request_web_url = ""
    finished_result.session_id = None
    finished_result.created_at = now
    finished_result.started_at = now
    finished_result.finished_at = now
    finished_result.question = None
    finished_result.merge_request_links.return_value = []
    finished_result.primary_merge_request_url.return_value = None
    finished_result.publish_errors = []

    caller = MagicMock(pk=1)
    with (
        patch("mcp_api.server.Run") as mock_model,
        patch("mcp_api.server.asyncio.sleep", new_callable=AsyncMock),
        patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=caller)),
    ):
        # First call is the initial fetch (running), then polling finds it finished
        mock_model.objects.aget = AsyncMock(side_effect=[running_result, finished_result])
        mock_model.DoesNotExist = Exception

        result = await get_job_status(job_id=job_id, wait=True)

    data = json.loads(result)
    assert data["status"] == "SUCCESSFUL"
    # 1 initial fetch + 1 poll
    assert mock_model.objects.aget.call_count == 2


@pytest.mark.django_db(transaction=True)
async def test_get_job_status_wait_not_found_then_appears():
    """When wait=True and the job doesn't exist yet, poll until it appears."""
    job_id = str(uuid.uuid4())
    now = datetime.now(UTC)

    finished_result = MagicMock()
    finished_result.id = uuid.UUID(job_id)
    finished_result.status = RunStatus.SUCCESSFUL
    finished_result.response_text = "Done"
    finished_result.merge_request_web_url = ""
    finished_result.session_id = None
    finished_result.created_at = now
    finished_result.started_at = now
    finished_result.finished_at = now
    finished_result.question = None
    finished_result.merge_request_links.return_value = []
    finished_result.primary_merge_request_url.return_value = None
    finished_result.publish_errors = []

    class _DoesNotExistError(Exception):
        pass

    caller = MagicMock(pk=1)
    with (
        patch("mcp_api.server.Run") as mock_model,
        patch("mcp_api.server.asyncio.sleep", new_callable=AsyncMock),
        patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=caller)),
    ):
        mock_model.DoesNotExist = _DoesNotExistError
        # Initial fetch raises DoesNotExist, then poll finds it
        mock_model.objects.aget = AsyncMock(side_effect=[_DoesNotExistError, _DoesNotExistError, finished_result])

        result = await get_job_status(job_id=job_id, wait=True)

    data = json.loads(result)
    assert data["status"] == "SUCCESSFUL"


@pytest.mark.django_db(transaction=True)
async def test_submit_job_batch_poll_db_exception_breaks_loop():
    """DB error during batch polling terminates the loop; unresolved jobs surface as RUNNING."""
    mock_result = MagicMock()
    mock_result.id = str(uuid.uuid4())

    with (
        patch("sessions.queue.run_job_task") as mock_task,
        patch("mcp_api.server.Run") as mock_model,
        _patch_acreate(),
        patch("mcp_api.server.asyncio.sleep", new_callable=AsyncMock),
        patch("mcp_api.server.MAX_POLL_DURATION", 4.0),
        patch("mcp_api.server.POLL_INTERVAL", 2.0),
    ):
        mock_task.aenqueue = AsyncMock(return_value=mock_result)
        mock_task.module_path = "sessions.executor.tasks.run_job_task"
        mock_model.objects.filter = MagicMock(side_effect=RuntimeError("DB down"))

        result = await submit_job(repos=[{"repo_id": "group/project", "ref": None}], prompt="Fix the bug", wait=True)

    data = json.loads(result)
    assert data["statuses"][0]["status"] == "RUNNING"


@pytest.mark.django_db(transaction=True)
async def test_get_job_status_db_exception():
    """Generic DB exception in get_job_status returns error response."""
    job_id = str(uuid.uuid4())

    class _DoesNotExistError(Exception):
        pass

    caller = MagicMock(pk=1)
    with (
        patch("mcp_api.server.Run") as mock_model,
        patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=caller)),
    ):
        mock_model.DoesNotExist = _DoesNotExistError
        mock_model.objects.aget = AsyncMock(side_effect=RuntimeError("DB connection lost"))

        result = await get_job_status(job_id=job_id)

    data = json.loads(result)
    assert "error" in data
    assert "Failed to retrieve job status" in data["error"]


# ---------------------------------------------------------------------------
# Helpers for list_repositories / list_topics tests
# ---------------------------------------------------------------------------


def _cat(slug: str, name: str, topics: list[str] | None = None, languages: dict[str, float] | None = None):
    from codebase.models import RepositoryCatalog

    return RepositoryCatalog(
        provider="gitlab",
        slug=slug,
        name=name,
        default_branch="main",
        html_url=f"https://example.com/{slug}",
        topics=topics or [],
        languages=languages or {},
    )


# ---------------------------------------------------------------------------
# list_repositories tests
# ---------------------------------------------------------------------------


async def test_list_repositories_default():
    rows = [_cat("group/alpha", "alpha", ["python", "backend"]), _cat("group/beta", "beta")]

    with patch("mcp_api.server.asearch_viewable_repositories", new=AsyncMock(return_value=rows)) as mock_search:
        data = await list_repositories()

    assert [r["slug"] for r in data["repositories"]] == ["group/alpha", "group/beta"]
    assert data["repositories"][0]["topics"] == ["python", "backend"]
    assert data["repositories"][0]["default_branch"] == "main"
    assert data["repositories"][0]["html_url"] == "https://example.com/group/alpha"
    assert data["next_cursor"] is None
    mock_search.assert_awaited_once_with(
        ANY, search=None, topics=None, language=None, limit=DEFAULT_LIST_LIMIT + 1, after_slug=None
    )


async def test_list_repositories_with_search():
    with patch(
        "mcp_api.server.asearch_viewable_repositories", new=AsyncMock(return_value=[_cat("group/alpha", "alpha")])
    ) as mock_search:
        data = await list_repositories(search="alpha")

    assert [r["slug"] for r in data["repositories"]] == ["group/alpha"]
    mock_search.assert_awaited_once_with(
        ANY, search="alpha", topics=None, language=None, limit=DEFAULT_LIST_LIMIT + 1, after_slug=None
    )


async def test_list_repositories_with_topics():
    rows = [_cat("group/alpha", "alpha", ["python"]), _cat("group/beta", "beta", ["python"])]

    with patch("mcp_api.server.asearch_viewable_repositories", new=AsyncMock(return_value=rows)) as mock_search:
        data = await list_repositories(topics=["python"])

    assert len(data["repositories"]) == 2
    mock_search.assert_awaited_once_with(
        ANY, search=None, topics=["python"], language=None, limit=DEFAULT_LIST_LIMIT + 1, after_slug=None
    )


async def test_list_repositories_with_language():
    rows = [_cat("group/alpha", "alpha", languages={"Python": 80.0})]

    with patch("mcp_api.server.asearch_viewable_repositories", new=AsyncMock(return_value=rows)) as mock_search:
        data = await list_repositories(language="Python")

    assert data["repositories"][0]["languages"] == {"Python": 80.0}
    mock_search.assert_awaited_once_with(
        ANY, search=None, topics=None, language="Python", limit=DEFAULT_LIST_LIMIT + 1, after_slug=None
    )


async def test_list_repositories_overflow_returns_cursor():
    """More matches than the window → truncated page plus a next_cursor anchored on its last slug."""
    rows = [_cat(f"group/repo-{i}", f"repo-{i}") for i in range(6)]

    with patch("mcp_api.server.asearch_viewable_repositories", new=AsyncMock(return_value=rows)):
        data = await list_repositories(limit=5)

    assert [r["slug"] for r in data["repositories"]] == [f"group/repo-{i}" for i in range(5)]
    assert data["next_cursor"] is not None
    assert _decode_repo_cursor(data["next_cursor"]) == "group/repo-4"


async def test_list_repositories_exactly_at_limit_has_no_cursor():
    """Exactly ``limit`` matches → full window, no next_cursor (negative boundary)."""
    rows = [_cat(f"group/repo-{i}", f"repo-{i}") for i in range(5)]

    with patch("mcp_api.server.asearch_viewable_repositories", new=AsyncMock(return_value=rows)):
        data = await list_repositories(limit=5)

    assert len(data["repositories"]) == 5
    assert data["next_cursor"] is None


async def test_list_repositories_cursor_is_forwarded_as_after_slug():
    with patch("mcp_api.server.asearch_viewable_repositories", new=AsyncMock(return_value=[])) as mock_search:
        await list_repositories(search="api", cursor=_encode_cursor({"slug": "group/repo-4"}))

    mock_search.assert_awaited_once_with(
        ANY, search="api", topics=None, language=None, limit=DEFAULT_LIST_LIMIT + 1, after_slug="group/repo-4"
    )


@pytest.mark.parametrize(
    "cursor",
    ["garbage", _encode_cursor({"slug": ""}), _encode_cursor({"slug": 123})],
    ids=[
        "unparseable",
        # An empty slug is falsy downstream, so accepting it would silently re-serve page 1 forever.
        "empty-slug-would-re-serve-page-one",
        # A non-string slug must not reach the ORM as a wrong-typed ``slug__gt`` lookup.
        "non-string-slug-would-reach-the-orm",
    ],
)
async def test_list_repositories_invalid_cursor_returns_error(cursor):
    with patch("mcp_api.server.asearch_viewable_repositories", new=AsyncMock(return_value=[])) as mock_search:
        data = await list_repositories(cursor=cursor)

    assert data["error"] == "Invalid cursor."
    mock_search.assert_not_awaited()


async def test_list_repositories_error_handling():
    with patch("mcp_api.server.asearch_viewable_repositories", new=AsyncMock(side_effect=RuntimeError("DB down"))):
        data = await list_repositories()

    assert "error" in data
    assert "Failed to list repositories" in data["error"]


@pytest.mark.django_db(transaction=True)
async def test_list_repositories_for_a_service_account_holds_only_its_listed_fresh_repositories(service_account):
    from datetime import timedelta

    from codebase.conf import settings as codebase_settings
    from codebase.models import RepositoryCatalog, ServiceAccountRepository

    provider = codebase_settings.CLIENT.value
    for slug, age in (("acme/listed", 0), ("acme/stale", 25), ("acme/unlisted", 0)):
        await RepositoryCatalog.objects.acreate(
            provider=provider, slug=slug, name=slug, synced_at=timezone.now() - timedelta(hours=age)
        )
    for slug in ("acme/listed", "acme/stale"):
        await ServiceAccountRepository.objects.acreate(service_account=service_account, provider=provider, repo_id=slug)

    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=service_account)):
        data = await list_repositories()

    assert [repo["slug"] for repo in data["repositories"]] == ["acme/listed"]


@pytest.mark.django_db(transaction=True)
class TestMCPThreadContinuation:
    async def test_response_includes_thread_id_and_status(self):
        with (
            patch("sessions.queue.run_job_task") as mock_task,
            _patch_acreate(),
            patch(
                "mcp_api.server.get_current_user", new=AsyncMock(return_value=MagicMock(pk=1, is_service_account=False))
            ),
            patch("sessions.admission.aresolve_repo_envs", new=AsyncMock(side_effect=lambda **kw: kw["repos"])),
        ):
            mock_task.aenqueue = AsyncMock(return_value=_mock_task())
            result = await submit_job(repos=[{"repo_id": "a/b", "ref": None}], prompt="x")
        data = json.loads(result)
        assert data["jobs"][0]["thread_id"]
        assert data["jobs"][0]["status"] in {"READY", "QUEUED"}

    async def test_thread_is_checked_before_the_override(self):
        user = MagicMock(pk=1)
        with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
            result = await submit_job(
                repos=[{"repo_id": "a/b", "ref": None}],
                prompt="x",
                agent_model="nopesuch:model-x",
                thread_id=str(uuid.uuid4()),
            )
        assert json.loads(result)["error"] == "thread_id not found"

    async def test_a_service_account_does_not_continue_a_thread_it_only_ran_in(self, service_account):
        thread_id = await amake_job_session()
        await Run.objects.acreate(
            session_id=thread_id, trigger_type=SessionOrigin.MCP_JOB, repo_id="a/b", user=service_account
        )

        with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=service_account)):
            result = await submit_job(repos=[{"repo_id": "a/b", "ref": None}], prompt="x", thread_id=thread_id)

        assert json.loads(result)["error"] == "thread_id not found"
        assert await Run.objects.filter(session_id=thread_id).acount() == 1

    async def test_owned_thread_still_gets_the_override_error(self, _default_mcp_user):
        thread_id = await amake_job_session(user=_default_mcp_user)

        result = await submit_job(
            repos=[{"repo_id": "a/b", "ref": None}], prompt="x", agent_model="nopesuch:model-x", thread_id=thread_id
        )

        assert "Unknown provider prefix 'nopesuch'" in json.loads(result)["error"]

    async def test_an_archived_session_is_not_continued(self, _default_mcp_user):
        thread_id = await amake_job_session(user=_default_mcp_user, archived_at=timezone.now())

        result = await submit_job(repos=[{"repo_id": "a/b", "ref": None}], prompt="x", thread_id=thread_id)

        assert json.loads(result)["error"] == "thread_id is archived; unarchive the session to continue it"

    async def test_owned_thread_is_forwarded_to_the_batch(self, _default_mcp_user):
        thread_id = await amake_job_session(user=_default_mcp_user)
        captured: dict = {}

        with _capture_asubmit_batch_runs(captured):
            await submit_job(repos=[{"repo_id": "a/b", "ref": None}], prompt="x", thread_id=uuid.UUID(thread_id))

        assert captured["thread_id"] == thread_id

    async def test_multi_repo_with_thread_id_rejected(self):
        result = await submit_job(
            repos=[{"repo_id": "a/b", "ref": None}, {"repo_id": "c/d", "ref": None}],
            prompt="x",
            thread_id=str(uuid.uuid4()),
        )
        data = json.loads(result)
        assert "exactly one repo" in data["error"]

    async def test_malformed_thread_id_rejected(self):
        user = MagicMock(pk=1)
        with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
            result = await submit_job(repos=[{"repo_id": "a/b", "ref": None}], prompt="x", thread_id="not-a-uuid")
        data = json.loads(result)
        assert "thread_id not found" in data["error"]

    async def test_non_string_thread_id_rejected(self):
        """Pins the TypeError arm: direct callers passing a non-str/non-UUID value get the
        opaque error instead of an unhandled 500."""
        user = MagicMock(pk=1)
        with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
            result = await submit_job(repos=[{"repo_id": "a/b", "ref": None}], prompt="x", thread_id=12345)
        data = json.loads(result)
        assert "thread_id not found" in data["error"]

    async def test_unauthenticated_user_rejected(self):
        """Without a resolvable user, submit_job must reject — not silently submit as user=None."""
        with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=None)):
            result = await submit_job(repos=[{"repo_id": "a/b", "ref": None}], prompt="x")
        data = json.loads(result)
        assert "Authentication failed" in data["error"]


@pytest.mark.django_db(transaction=True)
async def test_get_job_status_other_user_run_returns_not_found():
    """An MCP caller cannot read another user's Run by id."""
    from accounts.models import User

    # One user owns the Run
    owner = await User.objects.acreate_user(
        username="owner_mcp",
        email="owner_mcp@example.com",
        password="x",  # noqa: S106
    )
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.MCP_JOB, user=owner, repo_id="a/b"
    )
    run = await Run.objects.acreate(
        session=session, trigger_type=SessionOrigin.MCP_JOB, repo_id="a/b", status=RunStatus.SUCCESSFUL, user=owner
    )

    # A different caller tries to read the same Run id
    caller = await User.objects.acreate_user(
        username="caller_mcp",
        email="caller_mcp@example.com",
        password="x",  # noqa: S106
    )
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=caller)):
        result = await get_job_status(job_id=str(run.id))
    data = json.loads(result)
    assert "Job not found" in data["error"]


@pytest.mark.django_db(transaction=True)
async def test_get_job_status_waiting_input_carries_the_question():
    from accounts.models import User

    user = await User.objects.acreate_user(username="mcp_waiting", email="mcp_waiting@example.com", password="x")  # noqa: S106
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.MCP_JOB, user=user, repo_id="a/b"
    )
    run = await Run.objects.acreate(
        session=session,
        trigger_type=SessionOrigin.MCP_JOB,
        repo_id="a/b",
        user=user,
        status=RunStatus.WAITING_INPUT,
        result_summary="**Database** — Which?",
        question=SAMPLE_QUESTION_PAYLOAD,
    )

    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=user)):
        result = await get_job_status(job_id=str(run.id))

    data = json.loads(result)
    assert data["status"] == "WAITING_INPUT"
    assert data["question"] == SAMPLE_QUESTION_PAYLOAD
    assert data["result"] == "**Database** — Which?"


@pytest.mark.django_db(transaction=True)
async def test_list_repositories_unauthenticated_rejected():
    with patch("mcp_api.server.get_current_user", new=AsyncMock(return_value=None)):
        result = await list_repositories()
    assert "error" in result


@pytest.mark.django_db(transaction=True)
async def test_get_job_status_lists_artifacts(_default_mcp_user):
    run, artifact = await _run_with_artifact(_default_mcp_user, result_summary="Report published")

    data = json.loads(await get_job_status(job_id=str(run.id)))

    assert data["status"] == "SUCCESSFUL"
    assert data["result"] == "Report published"
    assert [a["id"] for a in data["artifacts"]] == [str(artifact.pk)]
    assert data["artifacts"][0]["url"] == (
        f"https://daiv.example.com/dashboard/sessions/{run.session_id}/artifacts/{artifact.pk}/"
    )
    assert data["artifacts"][0]["download_url"].endswith("/raw/?download=1")
    assert data["artifacts"][0]["kind"] == "markdown"


@pytest.mark.django_db(transaction=True)
async def test_get_job_status_returns_the_full_response_past_the_summary_cap(_default_mcp_user):
    from asgiref.sync import sync_to_async

    response_text = "x" * 2500
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.MCP_JOB, repo_id="a/b", user=_default_mcp_user
    )
    run = await Run.objects.acreate(
        session=session,
        trigger_type=SessionOrigin.MCP_JOB,
        repo_id="a/b",
        user=_default_mcp_user,
        status=RunStatus.SUCCESSFUL,
        result_summary=response_text[:2000],
        task_result=await sync_to_async(make_task_result)(return_value={"response": response_text}),
    )

    data = json.loads(await get_job_status(job_id=str(run.id)))

    assert data["result"] == response_text


async def _run_with_artifact(user, **run_kwargs) -> tuple[Run, object]:
    from django.contrib.sites.models import Site

    from asgiref.sync import sync_to_async

    await Site.objects.aupdate_or_create(pk=1, defaults={"domain": "daiv.example.com", "name": "DAIV"})
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.MCP_JOB, repo_id="group/project", user=user
    )
    run = await Run.objects.acreate(
        session=session,
        trigger_type=SessionOrigin.MCP_JOB,
        repo_id="group/project",
        user=user,
        status=RunStatus.SUCCESSFUL,
        **run_kwargs,
    )
    artifact = await sync_to_async(make_artifact)(run, filename="audit.md", content=b"# a", title="Audit")
    return run, artifact


@pytest.mark.django_db(transaction=True)
async def test_batch_response_lists_artifacts_per_finished_job(_default_mcp_user):
    run, artifact = await _run_with_artifact(_default_mcp_user)
    pending_id = str(uuid.uuid4())
    enqueue_response = {"jobs": [{"job_id": str(run.id)}, {"job_id": pending_id}], "failed": []}

    data = json.loads(await _batch_response("b1", enqueue_response, {str(run.id): run}))

    finished, pending = data["statuses"]
    assert [a["id"] for a in finished["artifacts"]] == [str(artifact.pk)]
    assert finished["artifacts_error"] is None
    assert pending == {"job_id": pending_id, "status": "RUNNING"}


@pytest.mark.django_db(transaction=True)
async def test_get_job_status_still_answers_when_artifacts_cannot_be_listed(_default_mcp_user):
    run, _artifact = await _run_with_artifact(_default_mcp_user)

    with patch("sessions.artifacts.aserialize_run_artifacts", AsyncMock(side_effect=RuntimeError("no site"))):
        data = json.loads(await get_job_status(job_id=str(run.id)))

    assert data["status"] == "SUCCESSFUL"
    assert data["artifacts"] == []
    assert "could not be listed" in data["artifacts_error"]
