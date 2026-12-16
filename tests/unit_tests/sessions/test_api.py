"""Tests for sessions.api.views — the session_turns endpoint."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, call, patch

from django.core.cache import cache
from django.utils import timezone

import pytest
from asgiref.sync import sync_to_async
from ninja.testing import TestAsyncClient
from sessions.hydration import HydratedThread
from sessions.inbox.drain import Drain
from sessions.models import (
    MergeRequestOwnership,
    Run,
    RunStatus,
    Session,
    SessionOrigin,
    SessionRepository,
    SessionSubmodule,
    SpendRecord,
)

from accounts.models import APIKey, User
from codebase.models import RepositoryCatalog, ServiceAccountRepository
from daiv.api import api
from tests.unit_tests.sessions.conftest import (
    delegate_messages,
    grant_read_access,
    make_artifact,
    make_coordinator,
    make_leg,
)


@pytest.fixture
def client():
    return TestAsyncClient(api)


@pytest.fixture
async def authed(db):
    """Return (APIKey, raw_key, user) for authenticated tests."""
    user = await User.objects.acreate_user(
        username="sessuser",
        email="sessuser@example.com",
        password="testpass123",  # noqa: S106
    )
    key_obj, raw = await APIKey.objects.create_key(user=user, name="Test")
    return key_obj, raw, user


def _auth_headers(raw_key: str) -> dict:
    return {"Authorization": f"Bearer {raw_key}"}


def _create_session(user=None, **kwargs) -> Session:
    defaults = {"thread_id": str(uuid.uuid4()), "origin": SessionOrigin.CHAT, "repo_id": "group/project", "ref": "main"}
    if user is not None:
        defaults["user"] = user
    defaults.update(kwargs)
    return Session.objects.create(**defaults)


def _create_run(session: Session, **kwargs) -> Run:
    defaults = {
        "session": session,
        "trigger_type": SessionOrigin.CHAT,
        "repo_id": session.repo_id,
        "status": RunStatus.SUCCESSFUL,
    }
    defaults.update(kwargs)
    return Run.objects.create(**defaults)


# ---------------------------------------------------------------------------
# auth gate
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_session_turns_rejects_anonymous_and_bad_token(db):
    """``session_turns`` sits behind AuthBearer/django_auth — anonymous or bad-token callers
    get 401 and never reach the session lookup (no transcript leak). Exercised through the
    real Django client so the SessionMiddleware ``django_auth`` needs is present (the ninja
    TestAsyncClient's mock request has no session)."""
    from django.test import Client
    from django.urls import reverse

    anon = Client()
    url = reverse("api:session_turns", kwargs={"thread_id": str(uuid.uuid4())})
    assert anon.get(url).status_code == 401, "anonymous should be 401"
    assert anon.get(url, HTTP_AUTHORIZATION="Bearer not-a-real-key").status_code == 401, "bad token should be 401"


# ---------------------------------------------------------------------------
# session_turns
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_session_turns_returns_built_turns(client, authed):
    """Patch ahydrate_thread to return two fake messages; response contains build_turns
    output and expired=False."""
    from langchain_core.messages import AIMessage, HumanMessage

    _key_obj, raw, user = authed

    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()),
        origin=SessionOrigin.CHAT,
        repo_id="group/project",
        ref="main",
        user=user,
        active_run_id=None,
    )

    fake_messages = [HumanMessage(content="hello", id="m-1"), AIMessage(content="world", id="m-2")]

    with patch(
        "sessions.page_state.ahydrate_thread",
        AsyncMock(return_value=HydratedThread(fake_messages, False, None, None, None)),
    ):
        resp = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    assert resp.status_code == 200
    data = resp.json()
    assert data["expired"] is False
    assert data["active"] is False
    # build_turns should produce one user turn and one assistant turn
    roles = [t["role"] for t in data["turns"]]
    assert "user" in roles
    assert "assistant" in roles


@pytest.mark.django_db(transaction=True)
async def test_session_turns_includes_run_status_marker_for_failed_run(client, authed):
    """The JSON poller endpoint runs annotate_transcript, not bare build_turns: a FAILED chat
    run whose message_id matches a hydrated human turn yields a run_status marker in the payload."""
    from langchain_core.messages import AIMessage, HumanMessage

    _key_obj, raw, user = authed

    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()),
        origin=SessionOrigin.CHAT,
        repo_id="group/project",
        ref="main",
        user=user,
        active_run_id=None,
    )
    await Run.objects.acreate(
        session=session,
        trigger_type=SessionOrigin.CHAT,
        repo_id="group/project",
        status=RunStatus.FAILED,
        message_id="m-1",
        error_message="Run failed. Check server logs for details.",
    )

    fake_messages = [HumanMessage(content="hello", id="m-1"), AIMessage(content="world", id="m-2")]

    with patch(
        "sessions.page_state.ahydrate_thread",
        AsyncMock(return_value=HydratedThread(fake_messages, False, None, None, None)),
    ):
        resp = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    assert resp.status_code == 200
    markers = [t for t in resp.json()["turns"] if t["role"] == "run_status"]
    assert len(markers) == 1
    assert markers[0]["status"] == "failed"
    assert markers[0]["message"] == "Run failed. Check server logs for details."


@pytest.mark.django_db(transaction=True)
async def test_session_turns_expired(client, authed):
    """ahydrate_thread returns (.., True, ..) -> {"turns": [], "expired": true, "active": false}."""
    _key_obj, raw, user = authed

    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()),
        origin=SessionOrigin.CHAT,
        repo_id="group/project",
        ref="main",
        user=user,
        active_run_id=None,
    )

    with patch(
        "sessions.page_state.ahydrate_thread", AsyncMock(return_value=HydratedThread([], True, None, None, None))
    ):
        resp = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    assert resp.status_code == 200
    data = resp.json()
    assert data["expired"] is True
    assert data["turns"] == []
    assert data["active"] is False


@pytest.mark.django_db(transaction=True)
async def test_session_turns_expired_still_returns_the_sessions_artifacts(client, authed):
    _key_obj, raw, user = authed
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="group/project", ref="main", user=user
    )
    run = await Run.objects.acreate(
        session=session, trigger_type=SessionOrigin.UI_JOB, repo_id="group/project", status=RunStatus.SUCCESSFUL
    )
    artifact = await sync_to_async(make_artifact)(run)

    with patch(
        "sessions.page_state.ahydrate_thread", AsyncMock(return_value=HydratedThread([], True, None, None, None))
    ):
        resp = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    assert resp.status_code == 200
    data = resp.json()
    assert data["expired"] is True
    assert [t["id"] for t in data["turns"]] == [f"run-{run.id}-artifacts"]
    assert [s["id"] for s in data["turns"][0]["segments"]] == [f"artifact-{artifact.id}"]


@pytest.mark.django_db(transaction=True)
async def test_session_turns_with_a_checkpoint_adds_no_artifact_turns(client, authed):
    from langchain_core.messages import HumanMessage

    _key_obj, raw, user = authed
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="group/project", ref="main", user=user
    )
    run = await Run.objects.acreate(
        session=session, trigger_type=SessionOrigin.UI_JOB, repo_id="group/project", status=RunStatus.SUCCESSFUL
    )
    await sync_to_async(make_artifact)(run)
    hydrated = HydratedThread([HumanMessage(content="hi", id="h1")], False, None, None, None)

    with patch("sessions.page_state.ahydrate_thread", AsyncMock(return_value=hydrated)):
        resp = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    assert resp.status_code == 200
    assert not any(t["id"].endswith("-artifacts") for t in resp.json()["turns"])


@pytest.mark.django_db(transaction=True)
async def test_session_turns_404_for_other_users_session(client, authed):
    """turns goes through the same by_owner scoping as status — a stranger's thread_id
    must 404 (no re-hydrated transcript leak), and ahydrate_thread is never reached."""
    _key_obj, raw, _user = authed
    other = await User.objects.acreate_user(
        username="other-turns",
        email="other-turns@example.com",
        password="x",  # noqa: S106
    )
    session_other = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.CHAT, repo_id="group/project", ref="main", user=other
    )

    hydrate = AsyncMock(return_value=HydratedThread([], False, None, None, None))
    with patch("sessions.page_state.ahydrate_thread", hydrate):
        resp = await client.get(f"/sessions/{session_other.thread_id}/turns", headers=_auth_headers(raw))

    assert resp.status_code == 404
    hydrate.assert_not_called()


@pytest.mark.django_db(transaction=True)
async def test_session_turns_serves_a_reader_of_the_sessions_repository(client, authed):
    """The detail page shows a session on a repo the caller can read, so its poller must not 404 on it."""
    _key_obj, raw, user = authed
    owner = await User.objects.acreate_user(username="owner-turns", email="owner-turns@example.com", password="x")  # noqa: S106
    await sync_to_async(grant_read_access)(user, "group/project")
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="group/project", ref="main", user=owner
    )

    with patch(
        "sessions.page_state.ahydrate_thread", AsyncMock(return_value=HydratedThread([], False, None, None, None))
    ):
        resp = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    assert resp.status_code == 200


@pytest.mark.django_db(transaction=True)
async def test_session_turns_expired_keeps_a_failed_runs_turns(client, authed):
    """An expired checkpoint still shows each failed run's prompt and marker, as the detail page does."""
    _key_obj, raw, user = authed
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="group/project", ref="main", user=user
    )
    run = await Run.objects.acreate(
        session=session,
        trigger_type=SessionOrigin.UI_JOB,
        repo_id="group/project",
        status=RunStatus.FAILED,
        prompt="fix the build",
        error_message="Run failed.",
    )

    with patch(
        "sessions.page_state.ahydrate_thread", AsyncMock(return_value=HydratedThread([], True, None, None, None))
    ):
        resp = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    turns = resp.json()["turns"]
    assert [(t["id"], t["role"]) for t in turns][0] == (f"run-{run.id}", "user")
    assert turns[1]["role"] == "run_status"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("heartbeat_age", "active"), [(timedelta(0), True), (timedelta(minutes=31), False)])
async def test_session_turns_active_needs_a_fresh_heartbeat(client, authed, heartbeat_age, active):
    """A holder past the staleness window is dead: the poller must stop, as the page no longer counts it in flight."""
    _key_obj, raw, user = authed
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()),
        origin=SessionOrigin.UI_JOB,
        repo_id="group/project",
        ref="main",
        user=user,
        active_run_id="holder-1",
        last_active_at=timezone.now() - heartbeat_age,
    )
    await Run.objects.acreate(
        session=session, trigger_type=SessionOrigin.UI_JOB, repo_id="group/project", status=RunStatus.RUNNING
    )

    with patch(
        "sessions.page_state.ahydrate_thread", AsyncMock(return_value=HydratedThread([], False, None, None, None))
    ):
        resp = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    assert resp.json()["active"] is active


@pytest.mark.django_db(transaction=True)
async def test_session_turns_names_the_live_run(client, authed):
    _key_obj, raw, user = authed
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="group/project", ref="main", user=user
    )
    run = await Run.objects.acreate(
        session=session,
        trigger_type=SessionOrigin.UI_JOB,
        repo_id="group/project",
        status=RunStatus.RUNNING,
        started_at=timezone.now(),
    )
    hydrated = AsyncMock(return_value=HydratedThread([], False, None, None, None))

    with patch("sessions.page_state.ahydrate_thread", hydrated):
        idle = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))
        await Session.objects.filter(pk=session.pk).aupdate(active_run_id="42", last_active_at=timezone.now())
        live = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    assert idle.json()["live_run"] is None
    assert live.json()["live_run"] == {"id": "42", "stoppable": False, "started_at": run.started_at.isoformat()}


@pytest.mark.django_db(transaction=True)
async def test_session_turns_waits_until_the_run_runs(client, authed):
    _key_obj, raw, user = authed
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="group/project", ref="main", user=user
    )
    run = await Run.objects.acreate(
        session=session,
        trigger_type=SessionOrigin.UI_JOB,
        repo_id="group/project",
        status=RunStatus.READY,
        prompt="please fix X",
    )
    hydrated = AsyncMock(return_value=HydratedThread([], False, None, None, None))

    with patch("sessions.page_state.ahydrate_thread", hydrated):
        ready = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))
        await Run.objects.filter(pk=run.pk).aupdate(status=RunStatus.RUNNING)
        unclaimed = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))
        await Session.objects.filter(pk=session.pk).aupdate(active_run_id=str(run.pk))
        running = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    assert ready.json()["waiting_since"] == run.created_at.isoformat()
    assert [t.get("pending") for t in ready.json()["turns"]] == [True]
    assert unclaimed.json()["waiting_since"] == run.created_at.isoformat()
    assert running.json()["waiting_since"] is None
    assert [(t["segments"][0]["content"], t.get("pending")) for t in running.json()["turns"]] == [
        ("please fix X", None)
    ]


@pytest.mark.django_db(transaction=True)
async def test_session_turns_offers_stop_only_to_the_sessions_owner(client, authed):
    _key_obj, raw, owner = authed
    reader = await User.objects.acreate_user(username="reader-turns", email="reader-turns@example.com", password="x")  # noqa: S106
    _reader_key, reader_raw = await APIKey.objects.create_key(user=reader, name="Reader")
    await sync_to_async(grant_read_access)(reader, "group/project")
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()),
        origin=SessionOrigin.CHAT,
        repo_id="group/project",
        ref="main",
        user=owner,
        active_run_id="agui-1",
    )
    await Run.objects.acreate(
        session=session, trigger_type=SessionOrigin.CHAT, repo_id="group/project", status=RunStatus.RUNNING
    )
    hydrated = AsyncMock(return_value=HydratedThread([], False, None, None, None))

    with patch("sessions.page_state.ahydrate_thread", hydrated):
        as_reader = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(reader_raw))
        as_owner = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    assert as_reader.json()["live_run"]["stoppable"] is False
    assert as_owner.json()["live_run"]["stoppable"] is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("trigger_type", "background"), [(SessionOrigin.DELEGATION_RESUME, True), (SessionOrigin.CHAT, False)]
)
async def test_session_turns_says_whether_background_work_is_in_flight(client, authed, trigger_type, background):
    """The detail page arms its transcript poller from this flag when a run starts after it rendered."""
    _key_obj, raw, user = authed
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()),
        origin=SessionOrigin.CHAT,
        repo_id="group/project",
        ref="main",
        user=user,
        active_run_id="holder-1",
        last_active_at=timezone.now(),
    )
    await Run.objects.acreate(
        session=session, trigger_type=trigger_type, repo_id="group/project", status=RunStatus.RUNNING
    )

    with patch(
        "sessions.page_state.ahydrate_thread", AsyncMock(return_value=HydratedThread([], False, None, None, None))
    ):
        resp = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    assert resp.json()["background"] is background


@pytest.mark.django_db(transaction=True)
async def test_session_turns_report_the_latest_run_for_the_page_header(client, authed):
    _key_obj, raw, user = authed
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="group/project", ref="main", user=user
    )
    await Run.objects.acreate(session=session, trigger_type=SessionOrigin.UI_JOB, repo_id="group/project")
    latest = await Run.objects.acreate(
        session=session,
        trigger_type=SessionOrigin.UI_JOB,
        repo_id="group/project",
        status=RunStatus.FAILED,
        prompt="fix it",
    )
    hydrated = HydratedThread([], False, None, None, None)

    with (
        patch("sessions.page_state.ahydrate_thread", AsyncMock(return_value=hydrated)),
        patch("sessions.page_state.runnable_repo_ids", side_effect=lambda user, ids: set(ids)),
    ):
        resp = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    assert resp.json()["latest_run"] == {
        "marker_id": f"run-status-{latest.id}",
        "label": "Failed",
        "variant": "failed",
        "finished_at": "",
        "retry": "fix it",
    }
    assert (resp.json()["ci"], resp.json()["watch"]) == ([], None)
    assert resp.json()["run_count"] == 2


@pytest.mark.django_db(transaction=True)
async def test_session_turns_show_delegated_jobs_current_state(client, authed):
    _key_obj, raw, user = authed
    coordinator = await sync_to_async(make_coordinator)(user)
    batch = uuid.uuid4()
    await sync_to_async(make_leg)(coordinator, batch, status=RunStatus.FAILED)
    messages = delegate_messages(batch)

    with patch(
        "sessions.page_state.ahydrate_thread", AsyncMock(return_value=HydratedThread(messages, False, None, None, None))
    ):
        resp = await client.get(f"/sessions/{coordinator.thread_id}/turns", headers=_auth_headers(raw))

    segment = next(s for t in resp.json()["turns"] for s in t["segments"] if s.get("name") == "delegate_jobs")
    assert [leg["state"] for leg in segment["legs"]] == ["failed"]


@pytest.mark.django_db(transaction=True)
async def test_session_turns_carry_delegations_and_leave_the_parent_to_the_page(client, authed):
    _key_obj, raw, user = authed
    coordinator = await sync_to_async(make_coordinator)(user, title="Parent work")
    leg = await sync_to_async(make_leg)(coordinator, uuid.uuid4(), status=RunStatus.FAILED)

    with patch(
        "sessions.page_state.ahydrate_thread", AsyncMock(return_value=HydratedThread([], False, None, None, None))
    ):
        parent = (await client.get(f"/sessions/{coordinator.thread_id}/turns", headers=_auth_headers(raw))).json()
        child = (await client.get(f"/sessions/{leg.session_id}/turns", headers=_auth_headers(raw))).json()

    assert parent["delegations"]["total"] == 1
    assert child["delegations"] is None
    assert "parent" not in child


@pytest.mark.django_db(transaction=True)
async def test_session_turns_carries_what_the_page_needs_to_settle_in_place(client, authed):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user, title="Fix the login redirect")
    merge_request = {
        "id": 5,
        "url": "",
        "title": "Fix",
        "draft": False,
        "source_branch": "daiv/fix",
        "working_branch": "daiv/fix",
    }
    diff_stats = {"files_changed": 2, "lines_added": 10, "lines_removed": 3}
    context_usage = {"used": 1200, "window": 200000}
    hydrated = HydratedThread([], False, merge_request, diff_stats, context_usage)

    with (
        patch("sessions.page_state.ahydrate_thread", AsyncMock(return_value=hydrated)),
        patch("sessions.page_state.aread_session_revision", AsyncMock(return_value=4)),
    ):
        data = (await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))).json()

    assert {
        key: data[key] for key in ("revision", "merge_request", "diff_stats", "context_usage", "thread_ref", "title")
    } == {
        "revision": 4,
        "merge_request": merge_request,
        "diff_stats": diff_stats,
        "context_usage": context_usage,
        "thread_ref": "daiv/fix",
        "title": "Fix the login redirect",
    }


@pytest.mark.django_db(transaction=True)
async def test_session_turns_keeps_the_keys_older_pages_read(client, authed):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user)

    with patch(
        "sessions.page_state.ahydrate_thread", AsyncMock(return_value=HydratedThread([], False, None, None, None))
    ):
        data = (await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))).json()

    assert {
        "turns",
        "active",
        "background",
        "waiting_since",
        "expired",
        "latest_run",
        "run_count",
        "delegations",
        "live_run",
        "ci",
        "watch",
        "up_next",
    } <= data.keys()


@pytest.mark.django_db(transaction=True)
async def test_session_turns_leaves_out_a_merge_request_it_did_not_look_up(client, authed):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user, ref="daiv/fix")
    run = await _create_run_async(session, trigger_type=SessionOrigin.UI_JOB, status=RunStatus.RUNNING)
    await Session.objects.filter(pk=session.pk).aupdate(active_run_id=str(run.pk), last_active_at=timezone.now())
    lookup = AsyncMock(return_value=None)
    hydrated = AsyncMock(return_value=HydratedThread([], False, None, None, None))

    with (
        patch("sessions.page_state.ahydrate_thread", hydrated),
        patch("sessions.repo_state.aget_existing_mr_payload", lookup),
    ):
        in_flight = (await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))).json()
        await Run.objects.filter(pk=run.pk).aupdate(status=RunStatus.SUCCESSFUL)
        settled = (await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))).json()

    assert in_flight["active"] is True
    assert "merge_request" not in in_flight
    assert settled["active"] is False
    assert settled["merge_request"] is None
    lookup.assert_awaited_once_with("group/project", "daiv/fix")


# ---------------------------------------------------------------------------
# session actions: rename, CI watch, archive
# ---------------------------------------------------------------------------


TURN_ON = {"on": True, "merge_request_iid": 7}
TURN_OFF = {"on": False, "merge_request_iid": 7}


@pytest.fixture
def no_hydration():
    """The toggle names its merge request, so reading the thread for one would be wasted work."""
    with patch("sessions.page_state.ahydrate_thread", AsyncMock(side_effect=AssertionError("hydrated"))):
        yield


@pytest.fixture
def watch_world(monkeypatch):
    """The CI watch's outside world: the repository's switch and the queued evaluations."""
    from types import SimpleNamespace

    from sessions.pipeline_watch.service import PipelineWatch

    world = SimpleNamespace(enabled=True, evaluations=[])

    def policy(*_args):
        return SimpleNamespace(enabled=world.enabled, max_attempts=3)

    class FakeTask:
        async def aenqueue(self, **kwargs):
            world.evaluations.append(kwargs)

    monkeypatch.setattr("sessions.api.views.PipelineWatch", lambda repo_id: PipelineWatch(repo_id, policy=policy()))
    monkeypatch.setattr("sessions.header.WatchPolicy", policy)
    monkeypatch.setattr("sessions.header.RepositoryConfig.get_config", lambda repo_id: None)
    monkeypatch.setattr("sessions.tasks.evaluate_pipeline_watch_task", FakeTask())
    return world


async def _own(session: Session, iid: int = 7, **fields) -> MergeRequestOwnership:
    return await MergeRequestOwnership.objects.acreate(
        repo_id=session.repo_id, merge_request_iid=iid, session=session, source_branch=f"daiv/b{iid}", **fields
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [("patch", "", {"title": "New"}), ("post", "/ci-watch", TURN_ON), ("post", "/archive", {"archived": True})],
)
def test_session_actions_reject_anonymous_callers(method, path, body):
    from django.test import Client

    resp = getattr(Client(), method)(f"/api/sessions/{uuid.uuid4()}{path}", data=body, content_type="application/json")
    assert resp.status_code == 401


@pytest.mark.django_db
def test_session_actions_need_the_csrf_token_from_a_browser(member_user):
    """The page posts with the cookie session, so the token the page sends is what stops a cross-site write."""
    from django.middleware.csrf import CSRF_SESSION_KEY, _get_new_csrf_string
    from django.test import Client

    session = _create_session(user=member_user, title="Old")
    browser = Client(enforce_csrf_checks=True)
    browser.force_login(member_user)
    url = f"/api/sessions/{session.thread_id}"

    refused = browser.patch(url, data={"title": "New"}, content_type="application/json")
    token = _get_new_csrf_string()
    store = browser.session
    store[CSRF_SESSION_KEY] = token
    store.save()
    accepted = browser.patch(url, data={"title": "New"}, content_type="application/json", HTTP_X_CSRFTOKEN=token)

    assert (refused.status_code, accepted.status_code) == (403, 200)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("path", "body"), [("", {"title": "New"}), ("/ci-watch", TURN_ON), ("/archive", {"archived": True})]
)
async def test_session_actions_404_on_a_session_the_caller_cannot_see(client, authed, watch_world, path, body):
    _key_obj, raw, _user = authed
    other = await User.objects.acreate_user(username="other-act", email="other-act@example.com", password="x")  # noqa: S106
    session = await sync_to_async(_create_session)(user=other, title="Theirs")
    method = client.patch if path == "" else client.post

    resp = await method(f"/sessions/{session.thread_id}{path}", json=body, headers=_auth_headers(raw))

    assert resp.status_code == 404
    await session.arefresh_from_db()
    assert (session.title, session.archived_at) == ("Theirs", None)
    assert watch_world.evaluations == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("path", "body"), [("", {"title": "New"}), ("/ci-watch", TURN_ON), ("/archive", {"archived": True})]
)
async def test_session_actions_403_for_a_reader_who_cannot_run_on_the_repo(client, authed, watch_world, path, body):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user, title="Mine")
    method = client.patch if path == "" else client.post

    with patch("sessions.api.views.can_run", return_value=False):
        resp = await method(f"/sessions/{session.thread_id}{path}", json=body, headers=_auth_headers(raw))

    assert resp.status_code == 403
    await session.arefresh_from_db()
    assert (session.title, session.archived_at) == ("Mine", None)
    assert watch_world.evaluations == []


@pytest.mark.django_db(transaction=True)
async def test_session_rename_trims_caps_and_saves_only_the_title(client, authed):
    from sessions.titling import MAX_TITLE_LENGTH

    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user, title="Old", ref="main")
    await Session.objects.filter(pk=session.pk).aupdate(ref="feature")

    resp = await client.patch(
        f"/sessions/{session.thread_id}", json={"title": "  " + "x" * 200 + "  "}, headers=_auth_headers(raw)
    )

    assert resp.status_code == 200
    assert resp.json() == {"title": "x" * MAX_TITLE_LENGTH}
    await session.arefresh_from_db()
    assert (session.title, session.ref) == ("x" * MAX_TITLE_LENGTH, "feature")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("title", ["", "   \n\t"])
async def test_session_rename_refuses_a_blank_title(client, authed, title):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user, title="Old")

    resp = await client.patch(f"/sessions/{session.thread_id}", json={"title": title}, headers=_auth_headers(raw))

    assert resp.status_code == 422
    await session.arefresh_from_db()
    assert session.title == "Old"


@pytest.mark.django_db(transaction=True)
async def test_session_archive_archives_and_unarchives_it_for_everyone_poking_its_page_on_a_change(client, authed):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user, archive_pending=True)
    url = f"/sessions/{session.thread_id}/archive"

    with (
        patch("sessions.api.views.asession_changed", new=AsyncMock()) as poke,
        patch.object(Drain, "start_logged", autospec=True) as drain,
    ):
        archived = await client.post(url, json={"archived": True}, headers=_auth_headers(raw))
        again = await client.post(url, json={"archived": True}, headers=_auth_headers(raw))
        await session.arefresh_from_db()
        marked = (session.archived_at is not None, session.archive_pending)
        restored = await client.post(url, json={"archived": False}, headers=_auth_headers(raw))

    assert [r.json()["archived"] for r in (archived, again, restored)] == [True, True, False]
    assert marked == (True, False)
    await session.arefresh_from_db()
    assert session.archived_at is None
    assert poke.await_args_list == [call(session.pk, needs_you=True), call(session.pk, needs_you=True)]
    assert [c.args[0].thread_id for c in drain.call_args_list] == [session.pk, session.pk]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("archived", [True, False])
async def test_a_persons_archive_or_unarchive_replaces_the_merges(client, authed, archived):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user, archived_at=timezone.now(), archived_by_merge=True)

    with patch.object(Drain, "start_logged", autospec=True):
        await client.post(
            f"/sessions/{session.thread_id}/archive", json={"archived": archived}, headers=_auth_headers(raw)
        )

    await session.arefresh_from_db()
    assert (session.archived_at is not None, session.archived_by_merge) == (archived, False)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("closed", "merged", "ref"),
    [(True, True, ""), (True, False, "daiv/fix"), (False, False, "daiv/fix")],
    ids=["merged", "closed", "open"],
)
async def test_unarchiving_a_session_leaves_only_merged_branches(client, authed, closed, merged, ref):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user, ref="daiv/fix", archived_at=timezone.now())
    extra = await SessionRepository.objects.acreate(session=session, position=1, repo_id="group/extra", ref="daiv/x")
    for repo_id, branch in (("group/project", "daiv/fix"), ("group/extra", "daiv/x")):
        await MergeRequestOwnership.objects.acreate(
            repo_id=repo_id, merge_request_iid=7, session=session, source_branch=branch, merged=merged,
            closed_at=timezone.now() if closed else None,
        )  # fmt: skip

    with patch.object(Drain, "start_logged", autospec=True):
        await client.post(
            f"/sessions/{session.thread_id}/archive", json={"archived": False}, headers=_auth_headers(raw)
        )

    await session.arefresh_from_db()
    await extra.arefresh_from_db()
    assert (session.archived_at, session.ref, extra.ref) == (None, ref, "daiv/x" if ref else "")


@pytest.mark.django_db(transaction=True)
async def test_archiving_a_session_recounts_its_owners_needs_you(client, authed):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user)
    url = f"/sessions/{session.thread_id}/archive"

    with (
        patch("core.ui_events.publisher.session_changed"),
        patch("core.ui_events.publisher.notifications_changed") as recount,
        patch("core.ui_events.publisher.runs_changed") as broadcast,
        patch.object(Drain, "start_logged", autospec=True),
    ):
        await client.post(url, json={"archived": True}, headers=_auth_headers(raw))
        archived = recount.call_count
        await client.post(url, json={"archived": True}, headers=_auth_headers(raw))
        again = recount.call_count
        await client.post(url, json={"archived": False}, headers=_auth_headers(raw))

    assert (archived, again, recount.call_count) == (1, 1, 2)
    assert {c.args for c in recount.call_args_list} == {(user.pk,)}
    broadcast.assert_not_called()


@pytest.mark.django_db(transaction=True)
async def test_session_ci_watch_off_stops_waking_the_session_for_that_merge_request(
    client, authed, watch_world, no_hydration
):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user)
    ownership = await _own(session, attempts=2)

    resp = await client.post(f"/sessions/{session.thread_id}/ci-watch", json=TURN_OFF, headers=_auth_headers(raw))

    assert resp.status_code == 200
    assert [item["watch_enabled"] for item in resp.json()["ci"]] == [False]
    assert resp.json()["watch"]["open"] is False
    await ownership.arefresh_from_db()
    assert (ownership.watch_enabled, ownership.attempts) == (False, 2)


@pytest.mark.django_db(transaction=True)
async def test_session_ci_watch_on_gives_the_attempts_back_and_asks_for_an_evaluation(
    client, authed, watch_world, no_hydration
):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user)
    ownership = await _own(session, watch_enabled=False, attempts=3)

    resp = await client.post(f"/sessions/{session.thread_id}/ci-watch", json=TURN_ON, headers=_auth_headers(raw))

    assert resp.status_code == 200
    assert resp.json()["watch"]["open"] is True
    await ownership.arefresh_from_db()
    assert (ownership.watch_enabled, ownership.attempts) == (True, 0)
    assert watch_world.evaluations == [{"repo_id": "group/project", "ref": "daiv/b7"}]


@pytest.mark.django_db(transaction=True)
async def test_session_ci_watch_on_is_refused_when_the_repository_has_the_watch_off(client, authed, watch_world):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user)
    ownership = await _own(session, watch_enabled=False)
    watch_world.enabled = False

    resp = await client.post(f"/sessions/{session.thread_id}/ci-watch", json=TURN_ON, headers=_auth_headers(raw))

    assert resp.status_code == 409
    assert (resp.json()["reason"], resp.json()["detail"]) == ("disabled", "CI fixes are turned off for this repository")
    await ownership.arefresh_from_db()
    assert ownership.watch_enabled is False


@pytest.mark.django_db(transaction=True)
async def test_session_ci_watch_is_refused_for_a_merge_request_the_session_does_not_own(client, authed, watch_world):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user)
    other = await sync_to_async(_create_session)(user=user)
    await _own(other)

    resp = await client.post(f"/sessions/{session.thread_id}/ci-watch", json=TURN_OFF, headers=_auth_headers(raw))

    assert resp.status_code == 409
    assert resp.json()["reason"] == "not_owned"
    assert (resp.json()["ci"], resp.json()["watch"]) == ([], None)
    assert await MergeRequestOwnership.objects.filter(watch_enabled=True).acount() == 1


@pytest.mark.django_db(transaction=True)
async def test_session_ci_watch_defaults_to_the_only_merge_request_the_session_owns(client, authed, watch_world):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user)
    ownership = await _own(session)

    resp = await client.post(f"/sessions/{session.thread_id}/ci-watch", json={"on": False}, headers=_auth_headers(raw))

    assert resp.status_code == 200
    await ownership.arefresh_from_db()
    assert ownership.watch_enabled is False


@pytest.mark.django_db(transaction=True)
async def test_session_ci_watch_needs_the_merge_request_when_the_session_owns_several(client, authed, watch_world):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user)
    await _own(session, 7)
    await _own(session, 8)

    resp = await client.post(f"/sessions/{session.thread_id}/ci-watch", json={"on": False}, headers=_auth_headers(raw))

    assert resp.status_code == 409
    assert resp.json()["reason"] == "not_owned"
    assert await MergeRequestOwnership.objects.filter(watch_enabled=True).acount() == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("repo_id", "turned_off"), [("", "group/project"), ("group/lib", "group/lib")])
async def test_session_ci_watch_names_the_repository_of_a_merge_request_sharing_its_iid(
    client, authed, watch_world, repo_id, turned_off
):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user)
    await _own(session)
    await MergeRequestOwnership.objects.acreate(
        repo_id="group/lib", merge_request_iid=7, session=session, source_branch="daiv/lib"
    )

    resp = await client.post(
        f"/sessions/{session.thread_id}/ci-watch", json=TURN_OFF | {"repo_id": repo_id}, headers=_auth_headers(raw)
    )

    assert resp.status_code == 200
    off = [o.repo_id async for o in MergeRequestOwnership.objects.filter(watch_enabled=False)]
    assert off == [turned_off]
    assert sorted((item["repo_id"], item["watch_enabled"]) for item in resp.json()["ci"]) == sorted([
        ("group/project", turned_off != "group/project"),
        ("group/lib", turned_off != "group/lib"),
    ])


@pytest.mark.django_db(transaction=True)
async def test_session_ci_watch_403_for_a_caller_who_cannot_run_on_the_merge_requests_repository(
    client, authed, watch_world
):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user)
    await MergeRequestOwnership.objects.acreate(
        repo_id="group/lib", merge_request_iid=7, session=session, source_branch="daiv/lib", watch_enabled=False
    )

    with patch("sessions.api.views.can_run", side_effect=lambda _user, repo_id: repo_id == session.repo_id):
        resp = await client.post(
            f"/sessions/{session.thread_id}/ci-watch",
            json=TURN_ON | {"repo_id": "group/lib"},
            headers=_auth_headers(raw),
        )

    assert resp.status_code == 403
    assert not await MergeRequestOwnership.objects.filter(watch_enabled=True).aexists()
    assert watch_world.evaluations == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("body", [{"merge_request_iid": 7}, {"on": True, "merge_request_iid": 0}])
async def test_session_ci_watch_validates_its_body(client, authed, watch_world, body):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user)

    resp = await client.post(f"/sessions/{session.thread_id}/ci-watch", json=body, headers=_auth_headers(raw))

    assert resp.status_code == 422


@pytest.mark.django_db(transaction=True)
async def test_session_turns_report_ci_on_the_merge_requests_the_session_owns(client, authed, watch_world):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user)
    await _own(session, attempts=1)

    hydrated = HydratedThread([], False, None, None, None)
    with (
        patch("sessions.page_state.ahydrate_thread", AsyncMock(return_value=hydrated)),
        patch("sessions.repo_state.aget_existing_mr_payload", AsyncMock(return_value=None)),
    ):
        resp = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    assert resp.json()["ci"] == [
        {
            "repo_id": session.repo_id,
            "merge_request_iid": 7,
            "status": "running",
            "label": "Waiting for CI",
            "tone": "attn",
            "failed_jobs": [],
            "attempts": 1,
            "max_attempts": 3,
            "watch_enabled": True,
            "explanation_run_id": None,
        }
    ]
    assert resp.json()["watch"] == {"state": "running", "label": "Waiting for CI", "tone": "attn", "open": True}


@pytest.mark.django_db(transaction=True)
async def test_session_turns_report_up_next(client, authed, member_user):
    from sessions.models import EventKind

    from tests.unit_tests.sessions.inbox.conftest import amake_event

    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user, active_run_id="chat-run")
    mine = await _create_run_async(session, status=RunStatus.QUEUED, trigger_type=SessionOrigin.CHAT, user=user)
    theirs = await _create_run_async(
        session, status=RunStatus.QUEUED, trigger_type=SessionOrigin.MR_WEBHOOK, user=member_user
    )
    chat = await amake_event(session, EventKind.CHAT_MESSAGE, run=mine, author=user)
    mention = await amake_event(session, EventKind.MENTION, run=theirs, author=member_user)

    hydrated = HydratedThread([], False, None, None, None)
    with patch("sessions.page_state.ahydrate_thread", AsyncMock(return_value=hydrated)):
        resp = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    groups = resp.json()["up_next"]["groups"]
    assert [(g["run_id"], [b["id"] for b in g["bubbles"]]) for g in groups] == [
        (str(mine.pk), [f"inbox-{chat.pk}"]),
        (str(theirs.pk), [f"inbox-{mention.pk}"]),
    ]
    assert "queued" not in resp.json()


@pytest.mark.django_db(transaction=True)
async def test_session_turns_report_no_up_next(client, authed):
    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user)

    hydrated = HydratedThread([], False, None, None, None)
    with patch("sessions.page_state.ahydrate_thread", AsyncMock(return_value=hydrated)):
        resp = await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    assert resp.json()["up_next"] is None


@pytest.mark.django_db(transaction=True)
async def test_up_next_endpoint_returns_the_payload(client, authed):
    from sessions.models import EventKind

    from tests.unit_tests.sessions.inbox.conftest import amake_event

    _key_obj, raw, user = authed
    session = await sync_to_async(_create_session)(user=user)
    comment = await amake_event(session, EventKind.COMMENT)

    resp = await client.get(f"/sessions/{session.thread_id}/up-next", headers=_auth_headers(raw))

    assert resp.status_code == 200
    assert [line["id"] for line in resp.json()["up_next"]["told"][0]["lines"]] == [f"inbox-{comment.pk}"]


@pytest.mark.django_db(transaction=True)
async def test_up_next_endpoint_404s_for_an_invisible_session(client, authed):
    _key_obj, raw, _user = authed
    other = await User.objects.acreate_user(username="other-up", email="other-up@example.com", password="x")  # noqa: S106
    session = await sync_to_async(_create_session)(user=other)

    resp = await client.get(f"/sessions/{session.thread_id}/up-next", headers=_auth_headers(raw))

    assert resp.status_code == 404


async def _create_run_async(session, **kwargs):
    return await Run.objects.acreate(session=session, repo_id=session.repo_id, **kwargs)


async def _spend_record(user=None, *, repo_id="acme/api", days_ago=0, cost="1", **fields):
    return await SpendRecord.objects.acreate(
        occurred_at=timezone.now() - timedelta(days=days_ago),
        trigger_type=SessionOrigin.CHAT,
        model="claude-sonnet-4-6",
        repo_id=repo_id,
        user=user,
        cost_usd=Decimal(cost),
        **fields,
    )


def _spend_range(days: int = 0) -> dict:
    today = timezone.localdate()
    return {"from": (today - timedelta(days=days)).isoformat(), "to": today.isoformat()}


@pytest.fixture
def _no_spend_throttle():
    cache.clear()
    yield
    cache.clear()


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("_no_spend_throttle")
class TestSpendRecordsApi:
    async def test_no_credentials_is_401(self, client):
        response = await client.get("/spend/records", query_params=_spend_range())

        assert response.status_code == 401

    @pytest.mark.parametrize(
        "params",
        [
            {},
            {"from": "2026-11-01"},
            {"from": "yesterday", "to": "2026-11-02"},
            {"from": "2026-11-02", "to": "2026-11-01"},
            {"from": "2026-01-01", "to": "2026-11-01"},
            {"from": "2026-11-01", "to": "2026-11-02", "cursor": "not-a-cursor"},
        ],
    )
    async def test_bad_params_are_400_with_a_short_detail(self, client, authed, params):
        _, raw, _ = authed

        response = await client.get("/spend/records", query_params=params, headers=_auth_headers(raw))

        assert response.status_code == 400
        assert set(response.json()) == {"detail"}

    async def test_pages_follow_the_cursor_until_it_is_null_and_skip_a_row_rewritten_behind_it(self, client, authed):
        _, raw, user = authed
        records = [await _spend_record(user, days_ago=index) for index in range(5)]

        seen, cursor = [], None
        with patch("sessions.api.views.SPEND_PAGE_SIZE", 2):
            while True:
                params = {**_spend_range(10), **({"cursor": cursor} if cursor else {})}
                response = await client.get("/spend/records", query_params=params, headers=_auth_headers(raw))
                assert response.status_code == 200
                body = response.json()
                seen.extend(item["occurred_at"] for item in body["items"])
                if len(seen) == 2:
                    await SpendRecord.objects.filter(pk=records[-1].pk).aupdate(cost_usd=Decimal("9"))
                cursor = body["next_cursor"]
                if cursor is None:
                    break

        assert len(seen) == 5
        assert seen == sorted(seen)

    async def test_a_member_key_sees_only_the_records_it_may(self, client, authed):
        _, raw, user = authed
        other = await User.objects.acreate_user(username="spender", email="spender@example.com")
        await sync_to_async(grant_read_access)(user, "acme/api")
        await _spend_record(other, repo_id="acme/api")
        await _spend_record(other, repo_id="acme/secret")

        response = await client.get("/spend/records", query_params=_spend_range(), headers=_auth_headers(raw))

        [item] = response.json()["items"]
        assert (item["repo_id"], item["person"], item["kind"], item["cost_usd"]) == (
            "acme/api",
            "spender",
            "run",
            "1.000000",
        )
        assert item["reported_cost_usd"] is None and item["cost_source"] == "unknown"

    async def test_the_mine_scope_keeps_what_the_caller_started(self, client, authed):
        _, raw, user = authed
        await _spend_record(user, repo_id="")
        await sync_to_async(grant_read_access)(user, "acme/api")
        await _spend_record(None, repo_id="acme/api")

        response = await client.get(
            "/spend/records", query_params={**_spend_range(), "scope": "mine"}, headers=_auth_headers(raw)
        )

        assert [item["person"] for item in response.json()["items"]] == ["sessuser"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("_no_spend_throttle")
class TestServiceAccountKeySeesOnlyItsOwn:
    @pytest.fixture
    async def rt(self, service_account):
        await RepositoryCatalog.objects.acreate(provider="gitlab", slug="acme/web-shop", synced_at=timezone.now())
        await ServiceAccountRepository.objects.acreate(
            service_account=service_account, provider="gitlab", repo_id="acme/web-shop"
        )
        _, raw = await APIKey.objects.create_key(user=service_account, name="RT key")
        return service_account, raw

    async def _expired_turns(self, client, raw: str, session: Session):
        with patch(
            "sessions.page_state.ahydrate_thread", AsyncMock(return_value=HydratedThread([], True, None, None, None))
        ):
            return await client.get(f"/sessions/{session.thread_id}/turns", headers=_auth_headers(raw))

    async def test_a_persons_session_on_a_listed_repository_is_not_found(self, client, rt, member_user):
        _, raw = rt
        session = await sync_to_async(_create_session)(user=member_user, repo_id="acme/web-shop")

        turns = await self._expired_turns(client, raw, session)
        up_next = await client.get(f"/sessions/{session.thread_id}/up-next", headers=_auth_headers(raw))

        assert (turns.status_code, up_next.status_code) == (404, 404)

    async def test_its_session_that_fetched_an_unlisted_submodule_is_shown(self, client, rt):
        account, raw = rt
        session = await sync_to_async(_create_session)(user=account, repo_id="acme/web-shop")
        await SessionSubmodule.objects.acreate(
            session=session,
            root_repo_id="acme/web-shop",
            parent_repo_id="acme/web-shop",
            path="vendor/lib",
            repo_id="acme/vendor-lib",
        )

        assert (await self._expired_turns(client, raw, session)).status_code == 200

    async def test_its_session_an_admin_continued_is_shown_whole_but_the_admins_run_is_not_its_own(
        self, client, rt, admin_user
    ):
        account, raw = rt
        session = await sync_to_async(_create_session)(user=account, repo_id="acme/web-shop")
        own = await _create_run_async(session, trigger_type=SessionOrigin.API_JOB, user=account)
        continued = await _create_run_async(session, trigger_type=SessionOrigin.CHAT, user=admin_user)
        own_artifact = await sync_to_async(make_artifact)(own)
        continued_artifact = await sync_to_async(make_artifact)(continued, filename="admin.md")
        await _spend_record(account, repo_id="acme/web-shop", session=session, run=own)
        await _spend_record(admin_user, repo_id="acme/web-shop", session=session, run=continued, cost="2")

        turns = await self._expired_turns(client, raw, session)
        own_job = await client.get(f"/jobs/{own.pk}", headers=_auth_headers(raw))
        continued_job = await client.get(f"/jobs/{continued.pk}", headers=_auth_headers(raw))
        spend = await client.get("/spend/records", query_params=_spend_range(), headers=_auth_headers(raw))

        assert turns.status_code == 200
        segments = [segment["id"] for turn in turns.json()["turns"] for segment in turn["segments"]]
        assert sorted(segments) == sorted([f"artifact-{own_artifact.id}", f"artifact-{continued_artifact.id}"])
        assert (own_job.status_code, continued_job.status_code) == (200, 404)
        assert [item["run_id"] for item in spend.json()["items"]] == [str(own.pk)]

    async def test_spend_holds_only_its_own_records(self, client, rt, member_user):
        account, raw = rt
        await _spend_record(account, repo_id="acme/web-shop")
        await _spend_record(member_user, repo_id="acme/web-shop")
        await _spend_record(None, repo_id="acme/web-shop")

        response = await client.get("/spend/records", query_params=_spend_range(), headers=_auth_headers(raw))

        assert [item["person"] for item in response.json()["items"]] == ["RT"]
