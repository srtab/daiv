import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from django.contrib.messages import get_messages
from django.test import RequestFactory
from django.urls import reverse

import pytest
from asgiref.sync import sync_to_async
from mcp_connectors.models import MCPServer
from ninja.testing import TestAsyncClient
from sessions.admission import AdmissionError, RepoAccessError, aresolve_mcp_overrides
from sessions.models import SessionOrigin
from sessions.services import BatchSubmitFailure, BatchSubmitResult

from chat.api.views import HandOffIn, create_hand_off
from daiv.api import api
from tests.unit_tests.mcp_connectors.helpers import only_servers
from tests.unit_tests.plugins.helpers import install, plugin_json

TWO = [{"repo_id": "a/b", "ref": "main"}, {"repo_id": "a/c", "ref": ""}]


def _headers(raw_key: str) -> dict:
    return {"Authorization": f"Bearer {raw_key}"}


def _result(*outcomes) -> BatchSubmitResult:
    return BatchSubmitResult(batch_id=uuid.uuid4(), outcomes=list(outcomes))


@pytest.fixture
def client():
    return TestAsyncClient(api)


@pytest.fixture
def submit():
    result = _result(MagicMock(), MagicMock())
    with patch("chat.api.views.asubmit_jobs", new=AsyncMock(return_value=result)) as mock:
        mock.result = result
        yield mock


async def _post(client: TestAsyncClient, raw: str, **body):
    return await client.post("/chat/batches", json={"prompt": "do it", "repos": TWO, **body}, headers=_headers(raw))


@pytest.mark.django_db(transaction=True)
async def test_a_hand_off_submits_one_ui_job_per_repository(client, authed, submit):
    _, raw, user = authed

    response = await _post(client, raw)

    assert response.status_code == 202
    assert response.json() == {"batch_id": str(submit.result.batch_id), "failed": []}
    kwargs = submit.await_args.kwargs
    assert kwargs["user"] == user
    assert kwargs["shared"] is False
    assert kwargs["thread_id"] is None
    assert kwargs["trigger_type"] == SessionOrigin.UI_JOB
    assert kwargs["prompt"] == "do it"
    assert [(t.repo_id, t.ref) for t in kwargs["repos"]] == [("a/b", "main"), ("a/c", "")]


@pytest.mark.django_db(transaction=True)
async def test_a_single_repository_hand_off_is_accepted(client, authed, submit):
    _, raw, _ = authed

    response = await _post(client, raw, repos=TWO[:1])

    assert response.status_code == 202
    assert [t.repo_id for t in submit.await_args.kwargs["repos"]] == ["a/b"]


@pytest.mark.django_db(transaction=True)
async def test_an_explicit_environment_is_passed_as_the_environment(client, authed, submit):
    _, raw, _ = authed

    await _post(client, raw, sandbox_environment_id="e-1")
    named = submit.await_args.kwargs["environment"]
    await _post(client, raw)

    assert named == "e-1"
    assert submit.await_args.kwargs["environment"] is None


@pytest.mark.django_db(transaction=True)
async def test_the_agent_override_is_passed_through(client, authed, submit):
    _, raw, _ = authed

    await _post(client, raw, agent_model="anthropic:claude-sonnet-5-5", agent_thinking_level="high")

    assert submit.await_args.kwargs["agent_model"] == "anthropic:claude-sonnet-5-5"
    assert submit.await_args.kwargs["agent_thinking_level"] == "high"


@pytest.mark.django_db(transaction=True)
async def test_an_untouched_mcp_selection_sends_no_overrides(client, authed, submit):
    _, raw, _ = authed

    await _post(client, raw)

    assert submit.await_args.kwargs["mcp_overrides"] is None


@pytest.mark.parametrize(
    ("selected", "stored"),
    [
        pytest.param({"sentry": False, "extra": True}, {"sentry": "off", "extra": "on"}, id="default-off-on-demand-on"),
        pytest.param({"sentry": False, "extra": False}, {"sentry": "off"}, id="all-off"),
        pytest.param({"sentry": True, "extra": False}, None, id="the-defaults"),
        pytest.param({"extra": True}, {"extra": "on"}, id="added-since-the-page"),
        pytest.param(["extra"], {"sentry": "off", "extra": "on"}, id="every-server-that-is-on"),
    ],
)
@pytest.mark.django_db(transaction=True)
async def test_a_touched_tools_selection_reaches_admission_as_switches(client, authed, submit, selected, stored):
    _, raw, user = authed
    await sync_to_async(only_servers)(("sentry", MCPServer.Status.ACTIVE), ("extra", MCPServer.Status.ON_DEMAND))

    await _post(client, raw, mcp_servers=selected)

    assert await aresolve_mcp_overrides(user, submit.await_args.kwargs["mcp_overrides"]) == stored


@pytest.mark.django_db(transaction=True)
async def test_a_hand_offs_plugin_switches_are_deviations_from_each_status(client, authed, submit):
    _, raw, user = authed
    await sync_to_async(install)(user, plugin_json(name="always"))
    await sync_to_async(install)(user, plugin_json(name="picked"), status="on-demand")

    await _post(client, raw)
    untouched = submit.await_args.kwargs["plugin_overrides"]
    await _post(client, raw, plugins={"always": False, "picked": True})

    assert untouched is None
    assert submit.await_args.kwargs["plugin_overrides"] == {"always": "off", "picked": "on"}


@pytest.mark.django_db(transaction=True)
async def test_a_hand_off_carries_the_switch_of_a_plugins_server(client, authed, submit):
    _, raw, user = authed
    await sync_to_async(only_servers)(("sentry", MCPServer.Status.ACTIVE))
    files = plugin_json(name="devkit", mcpServers={"docs": {"type": "http", "url": "https://mcp.example.com/mcp"}})
    await sync_to_async(install)(user, files)

    await _post(client, raw, mcp_servers={"sentry": True, "plugin:devkit:docs": False})

    stored = await aresolve_mcp_overrides(user, submit.await_args.kwargs["mcp_overrides"])
    assert stored == {"plugin:devkit:docs": "off"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("value", ["devkit", ["devkit"], {"devkit": "on"}, {"": True}])
async def test_a_hand_off_with_malformed_plugin_switches_starts_nothing(client, authed, submit, value):
    _, raw, _ = authed

    response = await _post(client, raw, plugins=value)

    assert response.status_code == 400
    submit.assert_not_awaited()


def _repos(count: int) -> list[dict]:
    return [{"repo_id": f"a/r{i}", "ref": ""} for i in range(count)]


@pytest.mark.parametrize(
    "repos",
    [
        pytest.param([], id="empty"),
        pytest.param("a/b", id="not-a-list"),
        pytest.param([{"repo_id": "a/b"}], id="no-ref"),
        pytest.param([TWO[0], TWO[0]], id="same-repository-and-ref-twice"),
        pytest.param(_repos(21), id="more-than-the-default-limit"),
    ],
)
@pytest.mark.django_db(transaction=True)
async def test_malformed_repos_are_refused(client, authed, submit, repos):
    _, raw, _ = authed

    response = await _post(client, raw, repos=repos)

    assert response.status_code in (400, 422)
    submit.assert_not_awaited()


@pytest.mark.django_db(transaction=True)
async def test_a_hand_off_over_the_limit_is_refused_naming_it(client, authed, submit, monkeypatch):
    _, raw, _ = authed
    monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", "3")

    response = await _post(client, raw, repos=_repos(4))

    assert response.status_code == 400
    assert "At most 3 repositories" in response.json()["detail"]
    submit.assert_not_awaited()


@pytest.mark.django_db(transaction=True)
async def test_a_raised_limit_hands_off_to_more_than_twenty(client, authed, submit, monkeypatch):
    _, raw, _ = authed
    monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", "50")

    response = await _post(client, raw, repos=_repos(50))

    assert response.status_code == 202
    assert len(submit.await_args.kwargs["repos"]) == 50


@pytest.mark.parametrize(
    ("error", "status"),
    [
        pytest.param(RepoAccessError(["a/b"]), 404, id="inaccessible-repository"),
        pytest.param(AdmissionError("no such environment"), 400, id="refused"),
    ],
)
@pytest.mark.django_db(transaction=True)
async def test_an_admission_refusal_maps_to_its_status(client, authed, submit, error, status):
    _, raw, _ = authed
    submit.side_effect = error

    response = await _post(client, raw)

    assert response.status_code == status
    assert response.json()["detail"] == str(error)


@pytest.mark.django_db(transaction=True)
async def test_a_partial_failure_returns_the_failures(client, authed, submit):
    _, raw, _ = authed
    submit.return_value = _result(MagicMock(), BatchSubmitFailure(repo_id="a/c", ref="", error="boom"))

    response = await _post(client, raw)

    assert response.status_code == 202
    assert response.json()["failed"] == [{"repo_id": "a/c", "ref": "", "error": "boom", "task_enqueued": False}]


@pytest.mark.django_db(transaction=True)
async def test_every_repository_failing_is_a_503(client, authed, submit):
    _, raw, _ = authed
    submit.return_value = _result(
        BatchSubmitFailure(repo_id="a/b", ref="main", error="x"), BatchSubmitFailure(repo_id="a/c", ref="", error="y")
    )

    response = await _post(client, raw)

    assert response.status_code == 503
    assert response.json()["detail"] == "No repository could be submitted: a/b, a/c"


@pytest.mark.django_db(transaction=True)
async def test_a_failure_whose_task_still_runs_is_not_a_503(client, authed, submit):
    _, raw, _ = authed
    submit.return_value = _result(BatchSubmitFailure(repo_id="a/b", ref="main", error="x", task_enqueued=True))

    response = await _post(client, raw, repos=TWO[:1])

    assert response.status_code == 202
    assert response.json()["failed"] == [{"repo_id": "a/b", "ref": "main", "error": "x", "task_enqueued": True}]


@pytest.mark.django_db(transaction=True)
async def test_an_unexpected_submit_error_is_logged_and_a_503(client, authed, submit, caplog):
    _, raw, user = authed
    submit.side_effect = RuntimeError("db down")

    response = await _post(client, raw)

    assert response.status_code == 503
    assert response.json()["detail"] == "Failed to submit the run. Please try again in a moment."
    record = next(r for r in caplog.records if r.getMessage() == "Failed to submit hand-off")
    assert (record.user_pk, record.repos) == (user.pk, ["a/b", "a/c"])


@pytest.mark.django_db(transaction=True)
async def test_a_blank_prompt_is_refused(client, authed, submit):
    _, raw, _ = authed

    response = await _post(client, raw, prompt="  \n ")

    assert response.status_code in (400, 422)
    submit.assert_not_awaited()


@pytest.mark.parametrize(
    "first",
    [
        pytest.param(MagicMock(), id="one-started"),
        pytest.param(BatchSubmitFailure(repo_id="a/b", ref="main", error="x", task_enqueued=True), id="one-still-runs"),
    ],
)
@pytest.mark.django_db
def test_a_partial_failure_warns_the_signed_in_user_of_the_lost_repositories(member_client, submit, first):
    submit.return_value = _result(first, BatchSubmitFailure(repo_id="a/c", ref="", error="boom"))

    response = member_client.post(
        reverse("api:chat_batches"), {"prompt": "do it", "repos": TWO}, content_type="application/json"
    )

    assert response.status_code == 202
    assert [str(m) for m in get_messages(response.wsgi_request)] == ["Some repositories failed to submit: a/c"]


@pytest.mark.django_db(transaction=True)
async def test_a_partial_failure_answers_a_request_without_message_storage(authed, submit):
    _, _, user = authed
    request = RequestFactory().post("/api/chat/batches")
    request.auth = user
    submit.return_value = _result(MagicMock(), BatchSubmitFailure(repo_id="a/c", ref="", error="boom"))

    status, body = await create_hand_off(request, HandOffIn(prompt="do it", repos=TWO))

    assert status == 202
    assert [failure.repo_id for failure in body.failed] == ["a/c"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("model_providers")
async def test_a_service_accounts_hand_off_on_an_unusable_default_model_is_refused(client, service_account):
    from sessions.models import Run, Session

    from accounts.models import APIKey, User

    await User.objects.filter(pk=service_account.pk).aupdate(default_agent_model="off:model-x")
    _, raw = await APIKey.objects.create_key(user=service_account, name="RT key")

    response = await _post(client, raw)

    assert response.status_code == 400
    assert response.json()["detail"].startswith("RT's default model, off:model-x, can't be used now")
    assert (await Run.objects.acount(), await Session.objects.acount()) == (0, 0)
