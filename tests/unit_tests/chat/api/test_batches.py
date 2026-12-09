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
        pytest.param(["extra"], {"sentry": "off", "extra": "on"}, id="default-off-on-demand-on"),
        pytest.param([], {"sentry": "off"}, id="all-off"),
        pytest.param(["sentry"], {}, id="the-defaults"),
    ],
)
@pytest.mark.django_db(transaction=True)
async def test_a_touched_tools_selection_reaches_admission_as_switches(client, authed, submit, selected, stored):
    _, raw, user = authed
    await sync_to_async(only_servers)(("sentry", MCPServer.Status.ACTIVE), ("extra", MCPServer.Status.ON_DEMAND))

    await _post(client, raw, mcp_servers=selected)

    assert await aresolve_mcp_overrides(user, submit.await_args.kwargs["mcp_overrides"]) == stored


@pytest.mark.parametrize(
    "repos",
    [
        pytest.param([], id="empty"),
        pytest.param("a/b", id="not-a-list"),
        pytest.param([{"repo_id": "a/b"}], id="no-ref"),
        pytest.param([TWO[0], TWO[0]], id="same-repository-and-ref-twice"),
        pytest.param([{"repo_id": f"a/r{i}", "ref": ""} for i in range(21)], id="more-than-twenty"),
    ],
)
@pytest.mark.django_db(transaction=True)
async def test_malformed_repos_are_refused(client, authed, submit, repos):
    _, raw, _ = authed

    response = await _post(client, raw, repos=repos)

    assert response.status_code in (400, 422)
    submit.assert_not_awaited()


@pytest.mark.django_db(transaction=True)
async def test_an_inaccessible_repository_is_an_opaque_404(client, authed):
    _, raw, _ = authed

    with patch("chat.api.views.asubmit_jobs", new=AsyncMock(side_effect=RepoAccessError(["a/b"]))):
        response = await _post(client, raw)

    assert response.status_code == 404


@pytest.mark.django_db(transaction=True)
async def test_an_admission_error_is_a_400_with_its_message(client, authed):
    _, raw, _ = authed

    with patch("chat.api.views.asubmit_jobs", new=AsyncMock(side_effect=AdmissionError("no such environment"))):
        response = await _post(client, raw)

    assert response.status_code == 400
    assert response.json()["detail"] == "no such environment"


@pytest.mark.django_db(transaction=True)
async def test_a_partial_failure_returns_the_failures(client, authed):
    _, raw, _ = authed
    result = _result(MagicMock(), BatchSubmitFailure(repo_id="a/c", ref="", error="boom"))

    with patch("chat.api.views.asubmit_jobs", new=AsyncMock(return_value=result)):
        response = await _post(client, raw)

    assert response.status_code == 202
    assert response.json()["failed"] == [{"repo_id": "a/c", "ref": "", "error": "boom"}]


@pytest.mark.django_db(transaction=True)
async def test_every_repository_failing_is_a_503(client, authed):
    _, raw, _ = authed
    result = _result(
        BatchSubmitFailure(repo_id="a/b", ref="main", error="x"), BatchSubmitFailure(repo_id="a/c", ref="", error="y")
    )

    with patch("chat.api.views.asubmit_jobs", new=AsyncMock(return_value=result)):
        response = await _post(client, raw)

    assert response.status_code == 503
    assert response.json()["detail"] == "No repository could be submitted: a/b, a/c"


@pytest.mark.django_db
def test_a_partial_failure_warns_the_signed_in_user(member_client):
    result = _result(MagicMock(), BatchSubmitFailure(repo_id="a/c", ref="", error="boom"))

    with patch("chat.api.views.asubmit_jobs", new=AsyncMock(return_value=result)):
        response = member_client.post(
            reverse("api:chat_batches"), {"prompt": "do it", "repos": TWO}, content_type="application/json"
        )

    assert response.status_code == 202
    assert [str(m) for m in get_messages(response.wsgi_request)] == ["Some repositories failed to submit: a/c"]


@pytest.mark.django_db(transaction=True)
async def test_a_partial_failure_answers_a_request_without_message_storage(authed):
    _, _, user = authed
    request = RequestFactory().post("/api/chat/batches")
    request.auth = user
    result = _result(MagicMock(), BatchSubmitFailure(repo_id="a/c", ref="", error="boom"))

    with patch("chat.api.views.asubmit_jobs", new=AsyncMock(return_value=result)):
        status, body = await create_hand_off(request, HandOffIn(prompt="do it", repos=TWO))

    assert status == 202
    assert [failure.repo_id for failure in body.failed] == ["a/c"]
