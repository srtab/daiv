import asyncio
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from django.utils import timezone

import pytest
from asgiref.sync import sync_to_async
from ninja.testing import TestAsyncClient
from sessions.inbox.chat_claim import ChatClaim
from sessions.models import (
    EventKind,
    InboxEvent,
    MergeRequestOwnership,
    Run,
    RunStatus,
    Session,
    SessionOrigin,
    SessionSubmodule,
    SpendRecord,
)
from sessions.multi_repo import ais_multi_repo, aload_extra_repos

from accounts.models import APIKey, User
from codebase.authorization import assert_can_run
from codebase.base import GitPlatform, Scope
from codebase.conf import settings as codebase_settings
from codebase.models import RepositoryCatalog, ServiceAccountRepository
from daiv.api import api
from tests.unit_tests.conftest import no_site_model, stub_sandbox_spec
from tests.unit_tests.plugins.helpers import install, plugin_json
from tests.unit_tests.sessions.conftest import active_holder, grant_access, subscribe
from tests.unit_tests.sessions.executor.conftest import disk_ctx
from tests.unit_tests.sessions.inbox.conftest import amake_event


@pytest.fixture
def client():
    return TestAsyncClient(api)


def _auth_headers(raw_key: str, **extra) -> dict:
    return {"Authorization": f"Bearer {raw_key}", **extra}


def _run_agent_input(**overrides) -> dict:
    return {
        "threadId": "t-1",
        "runId": "r-1",
        "state": {},
        "messages": [{"id": "m-1", "role": "user", "content": "hello"}],
        "tools": [],
        "context": [],
        "forwardedProps": {},
        **overrides,
    }


def _mock_stream(*_args, **_kwargs):
    """Factory that returns an async context manager yielding a MagicMock. Used to patch
    open_checkpointer() and set_runtime_ctx() during tests so we exercise the ownership
    path without hitting Redis or cloning a repo.
    """
    inner = disk_ctx(scope=Scope.GLOBAL, git_platform=GitPlatform.GITLAB)
    inner.repository.slug = "a/b"
    inner.repo.clone_seconds = 0.0
    # Mirror the requested ref so the executor's fallback-ref guard (sessions.executor.run._agent_run) doesn't fire.
    if "ref" in _kwargs:
        inner.repo.ref = _kwargs["ref"]
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=inner)
    ctx.__aexit__ = AsyncMock(return_value=None)
    return ctx


def _graph() -> MagicMock:
    """The compiled agent; its finished-turn checkpoint read comes back empty."""
    graph = MagicMock(aget_state=AsyncMock(return_value=None))
    graph.get_name.return_value = "DAIV Agent"
    return graph


@pytest.fixture
def patched_streamer():
    """Patch the streaming stack so the view runs to completion without touching Redis
    or cloning a repo, and expose ``ChatRunStreamer`` so tests can assert the kwargs the
    view constructed it with. ``events()`` returns an exhausted async generator.
    """

    async def _empty_stream(_input):
        if False:
            yield

    async def _empty_events():
        return
        yield  # pragma: no cover

    with (
        patch("core.checkpointer.open_checkpointer", _mock_stream),
        patch("automation.agent.context.set_runtime_ctx", _mock_stream),
        patch("automation.agent.graph.create_daiv_agent", new=AsyncMock(return_value=_graph())),
        patch("chat.api.streaming.RuntimeContextLangGraphAGUIAgent") as m_agent_cls,
        patch("chat.api.views.ChatRunStreamer") as m_streamer_cls,
    ):
        m_agent_cls.return_value = MagicMock(run=_empty_stream, graph_stream=None)
        m_streamer_cls.return_value = MagicMock(events=_empty_events)
        yield m_streamer_cls


@pytest.mark.django_db(transaction=True)
async def test_missing_repo_id_header_returns_404(client: TestAsyncClient, authed):
    _, raw, user = authed
    response = await client.post(
        "/chat/completions", json=_run_agent_input(), headers=_auth_headers(raw, **{"X-Ref": "main"})
    )
    assert response.status_code == 404
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_blank_ref_follows_up_a_session_started_without_one(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    """A job submitted without a ref leaves ``Session.ref`` blank until a run syncs it back, so the page sends
    ``X-Ref: ""``; the follow-up runs on the default branch instead of 404ing."""
    _, raw, user = authed
    await Session.objects.acreate(origin=SessionOrigin.API_JOB, thread_id="t-no-ref", user=user, repo_id="a/b", ref="")

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-no-ref"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": ""}),
    )
    assert response.status_code == 200
    await asyncio.gather(*captured_runs)
    assert patched_streamer.call_args.kwargs["ref"] == ""
    await user.adelete()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("merged", "ref"), [(True, ""), (False, "daiv/fix")])
async def test_a_turn_sent_from_the_merged_branch_its_session_left_runs_on_the_sessions_own(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer, merged, ref
):
    """The page sends the branch it last showed, which an unarchive it has not heard of yet may have changed."""
    _, raw, user = authed
    session = await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-left", user=user, repo_id="a/b", ref=""
    )
    await MergeRequestOwnership.objects.acreate(
        repo_id="a/b", merge_request_iid=7, session=session, source_branch="daiv/fix", merged=merged,
        closed_at=timezone.now(),
    )  # fmt: skip

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-left"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "daiv/fix"}),
    )

    assert response.status_code == 200
    await asyncio.gather(*captured_runs)
    assert patched_streamer.call_args.kwargs["ref"] == ref
    assert (await Run.objects.aget(session=session)).ref == ref
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_cross_user_thread_id_is_rejected(client: TestAsyncClient, authed):
    _, raw, user = authed
    other = await User.objects.acreate_user(
        username="owner",
        email="owner@example.com",
        password="x",  # noqa: S106
    )
    await Session.objects.acreate(origin=SessionOrigin.CHAT, thread_id="t-owned", user=other, repo_id="a/b", ref="main")

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-owned"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert response.status_code == 403
    await user.adelete()
    await other.adelete()


@pytest.mark.django_db(transaction=True)
async def test_unknown_thread_id_implicit_creates_thread(client: TestAsyncClient, authed, fake_redis, captured_runs):
    _, raw, user = authed
    with (
        stub_sandbox_spec(),
        patch("core.checkpointer.open_checkpointer", _mock_stream),
        patch("automation.agent.context.set_runtime_ctx", _mock_stream),
        patch("automation.agent.graph.create_daiv_agent", new=AsyncMock(return_value=_graph())),
        patch("chat.api.streaming.RuntimeContextLangGraphAGUIAgent") as m_agent_cls,
    ):
        m_instance = MagicMock()

        async def _empty_stream(_input):
            if False:  # generator that yields nothing
                yield

        m_instance.run = _empty_stream
        m_agent_cls.return_value = m_instance

        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId="t-new"),
            headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
        )
        assert response.status_code == 200
        await asyncio.gather(*captured_runs)

    created = await Session.objects.filter(thread_id="t-new").afirst()
    assert created is not None
    assert created.user_id == user.id
    assert created.repo_id == "a/b"
    assert created.ref == "main"
    # The finally block in ChatRunStreamer.events() clears the run slot after the stream completes.
    assert created.active_run_id is None
    assert await Run.objects.filter(session=created, status=RunStatus.SUCCESSFUL).aexists()
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_first_message_auto_resolves_user_env_onto_thread(
    client: TestAsyncClient, authed, fake_redis, captured_runs
):
    """When the first chat message omits the env header (Auto), the view resolves the env
    for the calling user + repo and stamps it on the freshly-created thread."""
    from sandbox_envs.models import SandboxEnvironment, Visibility

    _, raw, user = authed
    await SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).adelete()
    await SandboxEnvironment.objects.acreate(
        scope=Visibility.GLOBAL, name="Default", base_image="python:3.14", is_default=True
    )
    user_env = await SandboxEnvironment.objects.acreate(
        scope=Visibility.USER, user=user, name="mine", base_image="python:3.14", repo_ids=["a/b"]
    )

    with (
        patch("core.checkpointer.open_checkpointer", _mock_stream),
        patch("automation.agent.context.set_runtime_ctx", _mock_stream),
        patch("automation.agent.graph.create_daiv_agent", new=AsyncMock(return_value=_graph())),
        patch("chat.api.streaming.RuntimeContextLangGraphAGUIAgent") as m_agent_cls,
    ):
        m_instance = MagicMock()

        async def _empty_stream(_input):
            if False:
                yield

        m_instance.run = _empty_stream
        m_agent_cls.return_value = m_instance

        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId="t-auto"),
            headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
        )
        assert response.status_code == 200
        await asyncio.gather(*captured_runs)

    created = await Session.objects.aget(thread_id="t-auto")
    assert created.sandbox_environment_id == user_env.id
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_existing_thread_keeps_original_env_even_when_resolution_would_pick_another(
    client: TestAsyncClient, authed, fake_redis, captured_runs
):
    """``get_or_create_for_user`` only applies ``sandbox_environment`` on create. A second
    request whose Auto-resolution would pick a different env must NOT overwrite the thread."""
    from sandbox_envs.models import SandboxEnvironment, Visibility

    _, raw, user = authed
    await SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).adelete()
    original = await SandboxEnvironment.objects.acreate(
        scope=Visibility.GLOBAL, name="Original", base_image="python:3.14", is_default=True
    )
    # Pre-create the thread with the original env, simulating a prior first-message run.
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT,
        thread_id="t-keep",
        user=user,
        repo_id="a/b",
        ref="main",
        sandbox_environment=original,
    )
    # Now add a USER env that would win at Auto resolution; the existing thread must
    # ignore it because get_or_create_for_user only applies on create.
    await SandboxEnvironment.objects.acreate(
        scope=Visibility.USER, user=user, name="newer", base_image="python:3.14", repo_ids=["a/b"]
    )

    with (
        patch("core.checkpointer.open_checkpointer", _mock_stream),
        patch("automation.agent.context.set_runtime_ctx", _mock_stream),
        patch("automation.agent.graph.create_daiv_agent", new=AsyncMock(return_value=_graph())),
        patch("chat.api.streaming.RuntimeContextLangGraphAGUIAgent") as m_agent_cls,
    ):
        m_instance = MagicMock()

        async def _empty_stream(_input):
            if False:
                yield

        m_instance.run = _empty_stream
        m_agent_cls.return_value = m_instance

        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId="t-keep"),
            headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
        )
        assert response.status_code == 200
        await asyncio.gather(*captured_runs)

    thread = await Session.objects.aget(thread_id="t-keep")
    assert thread.sandbox_environment_id == original.id
    await user.adelete()


async def _multi_repo_session(user):
    from sessions.models import SessionRepository

    session = await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-multi", user=user, repo_id="a/b", ref="main"
    )
    await SessionRepository.objects.acreate(session=session, position=1, repo_id="a/extra")
    return session


async def _single_repo_session(user):
    return await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-single", user=user, repo_id="a/b", ref="main"
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("make_session", [_single_repo_session, _multi_repo_session], ids=["single-repo", "multi-repo"])
async def test_chat_turn_cannot_switch_a_sessions_repo(client: TestAsyncClient, authed, make_session):
    _, raw, user = authed
    session = await make_session(user)

    with patch("chat.api.views.aassert_repo_access", new=AsyncMock()):
        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId=session.thread_id),
            headers=_auth_headers(raw, **{"X-Repo-ID": "g/other", "X-Ref": "main"}),
        )

    assert response.status_code == 400
    assert "can't be changed" in response.json()["detail"]
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_chat_turn_naming_the_sessions_repo_in_another_case_runs_on_the_sessions_repo(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-case", user=user, repo_id="Group/Project", ref="main"
    )

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-case"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "group/project", "X-Ref": "main"}),
    )

    assert response.status_code == 200
    await asyncio.gather(*captured_runs)
    assert patched_streamer.call_args.kwargs["repo_id"] == "Group/Project"
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_chat_turn_on_multi_repo_session_keeps_its_repos(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    _, raw, user = authed
    await _multi_repo_session(user)

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-multi"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )

    assert response.status_code == 200
    await asyncio.gather(*captured_runs)
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_chat_turn_on_multi_repo_session_needs_access_to_every_repo(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    from codebase.authorization import RepositoryAccessDenied

    _, raw, user = authed
    await _multi_repo_session(user)

    def _deny_the_extra_repo(_user, repo_ids):
        if "a/extra" in repo_ids:
            raise RepositoryAccessDenied(["a/extra"])

    with patch("sessions.admission.assert_can_run", side_effect=_deny_the_extra_repo) as check:
        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId="t-multi"),
            headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
        )

    assert response.status_code == 404
    assert [list(c.args[1]) for c in check.call_args_list] == [["a/b"], ["a/b", "a/extra"]]
    assert captured_runs == []
    assert (await Session.objects.aget(thread_id="t-multi")).active_run_id is None
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_chat_turn_needs_read_access_to_every_fetched_submodule(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    from sessions.models import SessionSubmodule

    _, raw, user = authed
    session = await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-sub", user=user, repo_id="a/b", ref="main"
    )
    await SessionSubmodule.objects.acreate(
        session=session, root_repo_id="a/b", parent_repo_id="a/b", path="libs/core", repo_id="g/core"
    )

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-sub"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )

    assert response.status_code == 404
    assert captured_runs == []
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_auto_resolved_env_passed_to_streamer_on_first_turn(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    """First-turn Auto with a successful resolution → ``auto_resolved_env`` carries the
    {id, name, scope} of the resolved env so the streamer can swap the locked pill."""
    from sandbox_envs.models import SandboxEnvironment, Visibility

    _, raw, user = authed
    await SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).adelete()
    user_env = await SandboxEnvironment.objects.acreate(
        scope=Visibility.USER, user=user, name="mine", base_image="python:3.14", repo_ids=["a/b"]
    )

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-auto-emit"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert response.status_code == 200
    await asyncio.gather(*captured_runs)
    assert patched_streamer.call_args.kwargs["auto_resolved_env"] == {
        "id": str(user_env.id),
        "name": "mine",
        "scope": "user",
    }
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_existing_thread_auto_submit_does_not_emit_resolved_env(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    """Existing-thread Auto submit must NOT emit ``auto_resolved_env``: the freshly
    resolved env is discarded in favour of the thread's stored env, and emitting would
    mis-stamp the locked pill with a different env from the one actually running."""
    from sandbox_envs.models import SandboxEnvironment, Visibility

    _, raw, user = authed
    await SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).adelete()
    original = await SandboxEnvironment.objects.acreate(
        scope=Visibility.GLOBAL, name="Original", base_image="python:3.14", is_default=True
    )
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT,
        thread_id="t-existing-auto",
        user=user,
        repo_id="a/b",
        ref="main",
        sandbox_environment=original,
    )

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-existing-auto"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert response.status_code == 200
    await asyncio.gather(*captured_runs)
    assert patched_streamer.call_args.kwargs["auto_resolved_env"] is None
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_explicit_env_header_does_not_emit_resolved_env(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    """Explicit ``X-Sandbox-Env`` pick → no auto-resolution happened, so no emit. The
    locked pill already shows the picked env name client-side."""
    from sandbox_envs.models import SandboxEnvironment, Visibility

    _, raw, user = authed
    await SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).adelete()
    picked = await SandboxEnvironment.objects.acreate(
        scope=Visibility.USER, user=user, name="picked", base_image="python:3.14"
    )

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-explicit-env"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main", "X-Sandbox-Env": str(picked.id)}),
    )
    assert response.status_code == 200
    await asyncio.gather(*captured_runs)
    assert patched_streamer.call_args.kwargs["auto_resolved_env"] is None
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_exception_in_stream_clears_active_run_id_and_emits_run_error(
    client: TestAsyncClient, authed, fake_redis, captured_runs
):
    _, raw, user = authed
    await Session.objects.acreate(origin=SessionOrigin.CHAT, thread_id="t-boom", user=user, repo_id="a/b", ref="main")

    with (
        stub_sandbox_spec(),
        patch("core.checkpointer.open_checkpointer", _mock_stream),
        patch("automation.agent.context.set_runtime_ctx", _mock_stream),
        patch("automation.agent.graph.create_daiv_agent", new=AsyncMock(return_value=_graph())),
        patch("chat.api.streaming.RuntimeContextLangGraphAGUIAgent") as m_agent_cls,
    ):
        m_instance = MagicMock()

        async def _boom(_input):
            if False:
                yield
            raise RuntimeError("kaboom")

        m_instance.run = MagicMock(side_effect=_boom)
        m_agent_cls.return_value = m_instance

        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId="t-boom"),
            headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
        )
        assert response.status_code == 200
        assert response.json()["run_id"] == "r-1"
        await asyncio.gather(*captured_runs)

    m_instance.run.assert_called_once()
    refreshed = await Session.objects.aget(thread_id="t-boom")
    assert refreshed.active_run_id is None

    from sessions.live.relay import RunRelay

    published = "".join(
        fields.get("data", "") for _id, fields in fake_redis.streams[RunRelay("t-boom", "r-1").events_key]
    )
    assert "RUN_ERROR" in published
    assert "run_failed" in published
    # User-facing message must not leak the raw exception class/message.
    assert "kaboom" not in published
    assert "RuntimeError" not in published

    # ...and neither may the *stored* reason on the Run row (which the timeline renders
    # verbatim). The real finalize_chat_run runs here (not patched), so this asserts the
    # DB→timeline surface stays sanitized end-to-end, not just the SSE stream.
    failed_run = await Run.objects.aget(session_id="t-boom", status=RunStatus.FAILED)
    assert failed_run.error_message == "Run failed. Check server logs for details."
    assert "kaboom" not in failed_run.error_message
    assert "RuntimeError" not in failed_run.error_message
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_a_message_sent_while_a_run_holds_the_slot_joins_the_next_run(client: TestAsyncClient, authed):
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-busy", user=user, repo_id="a/b", ref="main", active_run_id="r-existing"
    )
    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-busy"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )

    assert response.status_code == 200
    event = await InboxEvent.objects.aget(session_id="t-busy")
    assert (event.kind, event.source_key, event.wake, event.author_id) == ("chat_message", "chat:m-1", True, user.pk)
    assert event.payload == {"text": "hello", "agui_message_id": "m-1"}
    next_run = await Run.objects.aget(pk=event.run_id)
    assert (next_run.status, next_run.trigger_type) == (RunStatus.QUEUED, SessionOrigin.CHAT)
    assert response.json() == {
        "run_id": "r-1",
        "thread_id": "t-busy",
        "queued": {"event_id": str(event.pk), "run_id": str(next_run.pk), "position": "next"},
    }
    assert await active_holder("t-busy") == "r-existing"
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_a_queued_message_answers_a_stream_caller_with_a_well_formed_ag_ui_stream(client, authed):
    import json

    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-busy", user=user, repo_id="a/b", ref="main", active_run_id="r-existing"
    )
    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-busy"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main", "Accept": "text/event-stream"}),
    )

    body = response.content.decode()
    frames = [json.loads(line.removeprefix("data:").strip()) for line in body.splitlines() if line.startswith("data:")]
    event = await InboxEvent.objects.aget(session_id="t-busy")
    assert [frame.get("type") for frame in frames] == ["RUN_STARTED", "CUSTOM", "RUN_FINISHED", None]
    assert frames[1] == {
        "type": "CUSTOM",
        "name": "daiv.queued",
        "value": {"event_id": str(event.pk), "run_id": str(event.run_id), "position": "next"},
    }
    assert frames[3] == {"reason": "finished"}
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_a_resent_message_is_queued_once(client: TestAsyncClient, authed):
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-busy", user=user, repo_id="a/b", ref="main", active_run_id="r-existing"
    )
    for run_id in ("r-1", "r-2"):
        await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId="t-busy", runId=run_id),
            headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
        )

    assert await InboxEvent.objects.filter(session_id="t-busy").acount() == 1
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_an_idle_turn_takes_the_pending_remembered_events(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    _, raw, user = authed
    session = await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-idle", user=user, repo_id="a/b", ref="main"
    )
    remembered = await amake_event(session, EventKind.MR_MERGED, merge_request_iid=3)

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-idle"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    await asyncio.gather(*captured_runs)

    assert response.json() == {"run_id": "r-1", "thread_id": "t-idle"}
    remembered = await InboxEvent.objects.aget(pk=remembered.pk)
    assert (remembered.state, remembered.claim_token) == ("taken", "r-1")
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_a_turn_on_an_archived_session_returns_400(client: TestAsyncClient, authed):
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-auto", user=user, repo_id="a/b", ref="main", archived_at=timezone.now()
    )
    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-auto"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "This session is archived. Unarchive it to send follow-ups."
    assert await active_holder("t-auto") is None
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_a_turn_sent_while_a_run_waits_to_start_is_queued_behind_it(client: TestAsyncClient, authed, chat_inbox):
    _, raw, user = authed
    session = await Session.objects.acreate(
        origin=SessionOrigin.UI_JOB, thread_id="t-waiting", user=user, repo_id="a/b", ref="main"
    )
    await Run.objects.acreate(session=session, trigger_type=SessionOrigin.UI_JOB, repo_id="a/b", status=RunStatus.READY)

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-waiting"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )

    assert response.status_code == 200
    assert response.json()["queued"]["event_id"]
    assert [call.args[0].thread_id for call in chat_inbox.drain.call_args_list] == ["t-waiting"]
    assert await active_holder("t-waiting") is None
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_a_turn_sent_while_a_next_run_is_queued_joins_it(client: TestAsyncClient, authed):
    _, raw, user = authed
    session = await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-next", user=user, repo_id="a/b", ref="main"
    )
    next_run = await Run.objects.acreate(
        session=session,
        trigger_type=SessionOrigin.PIPELINE_WEBHOOK,
        repo_id="a/b",
        ref="main",
        status=RunStatus.QUEUED,
        user=user,
    )
    await amake_event(session, run=next_run)

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-next"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )

    assert response.json()["queued"]["run_id"] == str(next_run.pk)
    assert await active_holder("t-next") is None
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_a_message_sent_from_a_busy_page_is_queued_even_when_the_run_just_ended(
    client: TestAsyncClient, authed, chat_inbox
):
    _, raw, user = authed
    await Session.objects.acreate(origin=SessionOrigin.CHAT, thread_id="t-ended", user=user, repo_id="a/b", ref="main")

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-ended", forwardedProps={"queue": True}),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )

    event = await InboxEvent.objects.aget(session_id="t-ended")
    assert response.json()["queued"]["event_id"] == str(event.pk)
    assert [call.args[0].thread_id for call in chat_inbox.drain.call_args_list] == ["t-ended"]
    assert await active_holder("t-ended") is None
    await user.adelete()


@pytest.fixture
def openrouter_provider(db):
    from core.models import Provider, ProviderType

    Provider.objects.filter(slug="openrouter").delete()
    return Provider.objects.create(
        slug="openrouter", provider_type=ProviderType.OPENROUTER, api_key="sk-test", is_enabled=True
    )


@pytest.mark.django_db(transaction=True)
async def test_first_turn_rejects_invalid_agent_override_and_does_not_persist(
    client: TestAsyncClient, authed, openrouter_provider
):
    """A malformed forwarded override must return 400 before any Session row is created.
    Without this guard the picker validator could be bypassed and we'd persist an invalid
    spec that later fails opaquely during the stream."""
    _, raw, user = authed
    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(
            threadId="t-bad-override", forwardedProps={"agent_model": "nopesuch:foo", "agent_thinking_level": ""}
        ),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert response.status_code == 400
    assert await Session.objects.filter(thread_id="t-bad-override").aexists() is False
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_divergent_override_on_existing_thread_returns_409(client: TestAsyncClient, authed, openrouter_provider):
    """Once a thread is pinned, a client supplying a different override must get a 409
    rather than silently running the persisted value — surfaces a bot bypassing the
    locked composer pill instead of letting the user think they switched models."""
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT,
        thread_id="t-pinned",
        user=user,
        repo_id="a/b",
        ref="main",
        agent_model="openrouter:anthropic/claude-haiku-4.5",
        agent_thinking_level="low",
    )

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(
            threadId="t-pinned",
            forwardedProps={"agent_model": "openrouter:anthropic/claude-opus-4.6", "agent_thinking_level": "high"},
        ),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert response.status_code == 409
    await user.adelete()


@pytest.fixture
def no_openrouter_provider(db):
    """Ensure no enabled ``openrouter`` provider exists, then bust the Provider cache."""
    from core.models import Provider

    Provider.objects.filter(slug="openrouter").delete()
    Provider.invalidate_cache()
    yield
    Provider.invalidate_cache()


@pytest.mark.django_db(transaction=True)
async def test_existing_thread_with_stale_persisted_override_returns_400(
    client: TestAsyncClient, authed, no_openrouter_provider
):
    """A thread pinned to a model whose provider was disabled after creation must
    surface a typed 400 before the stream starts, rather than blowing up deep in
    the agent with an opaque ``ValueError``."""
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT,
        thread_id="t-stale-pin",
        user=user,
        repo_id="a/b",
        ref="main",
        agent_model="openrouter:anthropic/claude-haiku-4.5",
        agent_thinking_level="low",
    )

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-stale-pin"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert response.status_code == 400
    assert "no longer available" in response.json()["detail"]
    await user.adelete()


@pytest.fixture
def disabled_openrouter_provider(db):
    """An ``openrouter`` Provider row exists but is_enabled=False — the "disabled
    not deleted" case the prior 400 path silently missed."""
    from core.models import Provider, ProviderType

    Provider.objects.filter(slug="openrouter").delete()
    Provider.objects.create(
        slug="openrouter", provider_type=ProviderType.OPENROUTER, api_key="sk-test", is_enabled=False
    )
    Provider.invalidate_cache()
    yield
    Provider.invalidate_cache()


@pytest.mark.django_db(transaction=True)
async def test_existing_thread_with_disabled_provider_returns_400(
    client: TestAsyncClient, authed, disabled_openrouter_provider
):
    """``is_enabled=False`` rows must also fail at the 400 boundary, not deep in
    ``get_model_kwargs`` mid-run."""
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT,
        thread_id="t-disabled-pin",
        user=user,
        repo_id="a/b",
        ref="main",
        agent_model="openrouter:anthropic/claude-haiku-4.5",
        agent_thinking_level="low",
    )

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-disabled-pin"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert response.status_code == 400
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_stale_pinned_model_wins_over_divergent_client_override(
    client: TestAsyncClient, authed, no_openrouter_provider
):
    """When a thread is both pinned to a stale model AND the client sends a
    divergent override, the 400 "start a new thread" must fire first — otherwise
    the 409 traps the user in a thread that cannot be run either way.

    Forwarded override carries only ``agent_thinking_level`` so it validates
    against the live Provider table (model is empty); the divergence then comes
    from the level mismatch with the persisted ``low``.
    """
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT,
        thread_id="t-stale-and-divergent",
        user=user,
        repo_id="a/b",
        ref="main",
        agent_model="openrouter:anthropic/claude-haiku-4.5",
        agent_thinking_level="low",
    )

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(
            threadId="t-stale-and-divergent", forwardedProps={"agent_model": "", "agent_thinking_level": "high"}
        ),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert response.status_code == 400
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_completion_denied_repo_returns_404_and_no_thread(client: TestAsyncClient, authed):
    from codebase.authorization import RepositoryAccessDenied

    _, raw, user = authed
    thread_id = str(uuid.uuid4())
    body = _run_agent_input(threadId=thread_id)

    with patch("sessions.admission.assert_can_run", side_effect=RepositoryAccessDenied(["group/repo"])):
        response = await client.post(
            "/chat/completions", json=body, headers=_auth_headers(raw, **{"X-Repo-ID": "group/repo", "X-Ref": "main"})
        )

    assert response.status_code == 404
    assert not await Session.objects.filter(thread_id=thread_id).aexists()
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_completion_as_a_service_account_on_an_unlisted_repo_returns_404_and_no_thread(
    client: TestAsyncClient, service_account
):
    from django.core.cache import cache

    from codebase.authorization import assert_can_run

    await cache.aclear()
    for slug in ("group/repo", "group/listed"):
        await RepositoryCatalog.objects.acreate(
            provider=codebase_settings.CLIENT.value, slug=slug, synced_at=timezone.now()
        )
    await ServiceAccountRepository.objects.acreate(
        service_account=service_account, provider=codebase_settings.CLIENT.value, repo_id="group/listed"
    )
    _, raw = await APIKey.objects.create_key(user=service_account, name="RT key")
    thread_id = str(uuid.uuid4())

    with patch("sessions.admission.assert_can_run", new=assert_can_run):
        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId=thread_id),
            headers=_auth_headers(raw, **{"X-Repo-ID": "group/repo", "X-Ref": "main"}),
        )

    assert response.status_code == 404
    assert not await Session.objects.filter(thread_id=thread_id).aexists()


REPOS = [
    {"repo_id": "a/b", "ref": "main"},
    {"repo_id": "a/theme", "ref": "develop"},
    {"repo_id": "a/common", "ref": ""},
]


async def _post_first_turn(client, raw, repos, *, thread_id="t-new"):
    return await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId=thread_id, forwardedProps={"repos": repos}),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )


async def _assert_nothing_created(thread_id="t-new"):
    assert not await Session.objects.filter(thread_id=thread_id).aexists()
    assert not await ais_multi_repo(thread_id)


@pytest.mark.django_db(transaction=True)
async def test_a_first_turn_over_several_repos_opens_a_multi_repo_session(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    _, raw, user = authed

    response = await _post_first_turn(client, raw, REPOS)

    assert response.status_code == 200
    await asyncio.gather(*captured_runs)
    rows = [(r.position, r.repo_id, r.ref) for r in await aload_extra_repos("t-new")]
    assert rows == [(1, "a/theme", "develop"), (2, "a/common", "")]
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_slashes_around_a_first_turns_repos_are_ignored(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    _, raw, user = authed
    repos = [{"repo_id": "/a/b/", "ref": "main"}, {"repo_id": "/a/theme", "ref": "develop"}]

    response = await _post_first_turn(client, raw, repos)

    assert response.status_code == 200
    await asyncio.gather(*captured_runs)
    assert [r.repo_id for r in await aload_extra_repos("t-new")] == ["a/theme"]
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_slashes_around_the_x_repo_id_header_are_ignored(client: TestAsyncClient, authed):
    from sessions.admission import RepoAccessError

    _, raw, user = authed
    check = AsyncMock(side_effect=RepoAccessError(["a/b"]))

    with patch("chat.api.views.aassert_repo_access", new=check):
        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId="t-new"),
            headers=_auth_headers(raw, **{"X-Repo-ID": "/a/b/", "X-Ref": "main"}),
        )

    assert response.status_code == 404
    assert check.await_args.args[1] == ["a/b"]
    await user.adelete()


@pytest.mark.parametrize(
    ("repos", "detail"),
    [
        pytest.param("a/b", "a list of", id="not-a-list"),
        pytest.param([], "a list of", id="empty-list"),
        pytest.param(["a/b"], "a list of", id="entry-not-an-object"),
        pytest.param([{"repo_id": 7, "ref": "main"}], "a list of", id="non-str-repo-id"),
        pytest.param([{"repo_id": "a/b", "ref": 3}], "a list of", id="non-str-ref"),
        pytest.param([{"repo_id": "  ", "ref": "main"}], "a list of", id="blank-repo-id"),
        pytest.param([{"repo_id": " / ", "ref": "main"}], "a list of", id="slashes-only-repo-id"),
        pytest.param([REPOS[1], REPOS[0]], "must start with", id="not-the-header-repository-first"),
        pytest.param(
            [REPOS[0], *({"repo_id": f"a/r{i}", "ref": ""} for i in range(5))], "at most 5", id="more-than-five"
        ),
        pytest.param(
            [REPOS[0], {"repo_id": "a/theme", "ref": ""}, {"repo_id": "a/theme", "ref": "other"}],
            "a/theme",
            id="same-repository-twice",
        ),
    ],
)
@pytest.mark.django_db(transaction=True)
async def test_malformed_repos_are_refused(client: TestAsyncClient, authed, repos, detail):
    _, raw, user = authed

    response = await _post_first_turn(client, raw, repos)

    assert response.status_code == 400
    assert detail in response.json()["detail"]
    await _assert_nothing_created()
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_a_first_turn_needs_access_to_every_listed_repo(client: TestAsyncClient, authed):
    from codebase.authorization import RepositoryAccessDenied

    _, raw, user = authed

    def _deny_the_theme_repo(_user, repo_ids):
        if "a/theme" in repo_ids:
            raise RepositoryAccessDenied(["a/theme"])

    with patch("sessions.admission.assert_can_run", side_effect=_deny_the_theme_repo):
        response = await _post_first_turn(client, raw, REPOS)

    assert response.status_code == 404
    await _assert_nothing_created()
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_a_single_entry_list_opens_a_single_repo_session(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    _, raw, user = authed

    response = await _post_first_turn(client, raw, [REPOS[0]])

    assert response.status_code == 200
    await asyncio.gather(*captured_runs)
    assert await Session.objects.filter(thread_id="t-new").aexists()
    assert not await ais_multi_repo("t-new")
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_repos_on_a_continuation_are_ignored(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    _, raw, user = authed
    await Session.objects.acreate(origin=SessionOrigin.CHAT, thread_id="t-1", user=user, repo_id="a/b", ref="main")

    response = await _post_first_turn(client, raw, REPOS, thread_id="t-1")

    assert response.status_code == 200
    await asyncio.gather(*captured_runs)
    assert not await ais_multi_repo("t-1")
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_a_first_turn_runs_on_the_model_only_its_main_repository_sets(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    _, raw, user = authed

    with no_site_model(**{"a/b": "openrouter:m"}):
        accepted = await _post_first_turn(client, raw, REPOS)
    with no_site_model(**{"a/theme": "openrouter:m"}):
        refused = await _post_first_turn(client, raw, REPOS, thread_id="t-other")

    assert (accepted.status_code, refused.status_code) == (200, 400)
    await asyncio.gather(*captured_runs)
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_auto_resolves_each_extra_repos_own_environment(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    from sandbox_envs.models import SandboxEnvironment, Visibility

    _, raw, user = authed
    await SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).adelete()
    main_env = await SandboxEnvironment.objects.acreate(
        scope=Visibility.USER, user=user, name="main", base_image="python:3.14", repo_ids=["a/b"]
    )
    theme_env = await SandboxEnvironment.objects.acreate(
        scope=Visibility.USER, user=user, name="theme", base_image="node:24", repo_ids=["a/theme"]
    )

    response = await _post_first_turn(client, raw, REPOS)

    assert response.status_code == 200
    await asyncio.gather(*captured_runs)
    session = await Session.objects.aget(thread_id="t-new")
    rows = [(r.repo_id, r.sandbox_environment_id) for r in await aload_extra_repos("t-new")]
    assert session.sandbox_environment_id == main_env.id
    assert rows == [("a/theme", theme_env.id), ("a/common", None)]
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_extra_repo_ids_are_stripped(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    _, raw, user = authed

    response = await _post_first_turn(client, raw, [REPOS[0], {"repo_id": " a/theme ", "ref": "develop"}])

    assert response.status_code == 200
    await asyncio.gather(*captured_runs)
    assert [r.repo_id for r in await aload_extra_repos("t-new")] == ["a/theme"]
    await user.adelete()


@pytest.fixture
async def ondemand_global_mcp():
    """A non-default (on-demand) global MCP server named ``b`` — checking it produces
    an override ``{"b": "on"}`` since it is not in the default (active) set. Clears any
    seeded servers so ``b`` is the only pool member and the diff is unambiguous."""
    from mcp_connectors.models import MCPServer

    await MCPServer.objects.all().adelete()
    return await MCPServer.objects.acreate(
        name="b",
        scope=MCPServer.Visibility.GLOBAL,
        status=MCPServer.Status.ON_DEMAND,
        transport=MCPServer.Transport.HTTP,
        url="http://mcp-b.internal/mcp",
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("servers", [{"b": True}, ["b"]], ids=["switches", "every-server-that-is-on"])
async def test_chat_creation_stamps_mcp_overrides(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer, ondemand_global_mcp, servers
):
    """A first turn that switches on ``b``, an on-demand global, stores ``{"b": "on"}`` on the created Session."""
    from django.core.cache import cache

    _, raw, user = authed
    await cache.aclear()  # isolate from the shared per-user job-throttle bucket
    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-mcp-new", forwardedProps={"mcp_servers": servers}),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert response.status_code == 200
    await asyncio.gather(*captured_runs)

    created = await Session.objects.aget(thread_id="t-mcp-new")
    assert created.mcp_overrides == {"b": "on"}
    assert patched_streamer.call_args.kwargs["mcp_overrides"] == {"b": "on"}
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_chat_retunes_mcp_selection_on_an_existing_thread(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer, ondemand_global_mcp
):
    """Unlike the model and the env, the Tools selection is not pinned: a divergent
    selection retunes the thread and runs, while an omitted ``mcp_servers`` leaves the
    stored one alone."""
    from django.core.cache import cache

    _, raw, user = authed
    await cache.aclear()  # isolate from the shared per-user job-throttle bucket
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT,
        thread_id="t-mcp-retune",
        user=user,
        repo_id="a/b",
        ref="main",
        mcp_overrides={"b": "on"},
    )

    # Unchecking "b" diffs back to {} — stored and run, not rejected.
    divergent = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-mcp-retune", forwardedProps={"mcp_servers": {"b": False}}),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert divergent.status_code == 200
    await asyncio.gather(*captured_runs)
    assert patched_streamer.call_args.kwargs["mcp_overrides"] == {}
    session = await Session.objects.aget(thread_id="t-mcp-retune")
    assert session.mcp_overrides == {}

    # Omitted mcp_servers keeps the retuned value rather than resetting it.
    await cache.aclear()
    await Session.objects.filter(thread_id="t-mcp-retune").aupdate(active_run_id=None)
    omitted = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-mcp-retune"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert omitted.status_code == 200
    await asyncio.gather(*captured_runs)
    assert patched_streamer.call_args.kwargs["mcp_overrides"] == {}
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_chat_rejects_malformed_mcp_servers_payload(client: TestAsyncClient, authed):
    """A malformed ``mcp_servers`` is a client error, not a crash or a bare string misread as server names, and
    creates no Session."""
    from django.core.cache import cache

    _, raw, user = authed
    for i, bad in enumerate([123, [["x"]], "b", {"b": "on"}]):
        await cache.aclear()  # isolate from the shared per-user job-throttle bucket
        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId=f"t-mcp-bad-{i}", forwardedProps={"mcp_servers": bad}),
            headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
        )
        assert response.status_code == 400, bad
        assert await Session.objects.filter(thread_id=f"t-mcp-bad-{i}").aexists() is False
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_chat_mcp_selection_is_pool_relative_across_status_flip(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    """The stored value is a pool-relative diff, not a name set, and it is recomputed every
    turn. ``b`` is active (a default) at creation — selecting it diffs to ``{}`` — then the
    admin demotes it to on-demand. Re-sending the same visual selection re-diffs against the
    new pool to ``{"b": "on"}``, so the user keeps the server they picked."""
    from django.core.cache import cache

    from mcp_connectors.models import MCPServer

    _, raw, user = authed
    await cache.aclear()  # isolate from the shared per-user job-throttle bucket
    await MCPServer.objects.all().adelete()
    server = await MCPServer.objects.acreate(
        name="b",
        scope=MCPServer.Visibility.GLOBAL,
        status=MCPServer.Status.ACTIVE,
        transport=MCPServer.Transport.HTTP,
        url="http://mcp-b.internal/mcp",
    )
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-mcp-flip", user=user, repo_id="a/b", ref="main", mcp_overrides={}
    )

    server.status = MCPServer.Status.ON_DEMAND
    await server.asave(update_fields=["status"])

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-mcp-flip", forwardedProps={"mcp_servers": ["b"]}),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert response.status_code == 200
    await asyncio.gather(*captured_runs)

    session = await Session.objects.aget(thread_id="t-mcp-flip")
    assert session.mcp_overrides == {"b": "on"}
    assert patched_streamer.call_args.kwargs["mcp_overrides"] == {"b": "on"}
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_chat_forwards_the_sessions_external_refs_to_the_streamer(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    """References declared when a thread was submitted via the API keep reaching the publisher on
    later chat turns, because they live on the session row."""
    from django.core.cache import cache

    from automation.agent.references import ExternalRef

    _, raw, user = authed
    await cache.aclear()  # isolate from the shared per-user job-throttle bucket
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT,
        thread_id="t-refs",
        user=user,
        repo_id="a/b",
        ref="main",
        external_refs=[{"key": "PROJ-9", "provider": "jira", "url": "https://jira.example.com/PROJ-9"}],
    )

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-refs"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert response.status_code == 200
    await asyncio.gather(*captured_runs)

    assert patched_streamer.call_args.kwargs["external_refs"] == (
        ExternalRef(key="PROJ-9", provider="jira", url="https://jira.example.com/PROJ-9", relation="relates"),
    )
    await user.adelete()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("value", [[""], list(range(201)), ["x" * 300]])
async def test_chat_rejects_out_of_bounds_mcp_servers_payload(client: TestAsyncClient, authed, value):
    """Shape alone is not enough: an unbounded count or an over-long name would reach the
    JSON column, since ``diff_selection`` drops unknown names only after holding them."""
    from django.core.cache import cache

    _, raw, user = authed
    await cache.aclear()  # isolate from the shared per-user job-throttle bucket
    thread_id = f"t-mcp-bounds-{uuid.uuid4()}"
    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId=thread_id, forwardedProps={"mcp_servers": value}),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert response.status_code == 400
    assert await Session.objects.filter(thread_id=thread_id).aexists() is False
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_a_rejected_duplicate_run_does_not_rewrite_the_selection(
    client: TestAsyncClient, authed, fake_redis, patched_streamer, ondemand_global_mcp
):
    """The stored selection is a memory of what the last turn ran with, so a queued turn that has not run must not
    leave one behind — hence the write lands after ``SessionLock.try_claim``."""
    from django.core.cache import cache

    _, raw, user = authed
    await cache.aclear()  # isolate from the shared per-user job-throttle bucket
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT,
        thread_id="t-mcp-locked",
        user=user,
        repo_id="a/b",
        ref="main",
        mcp_overrides={"b": "on"},
        active_run_id="someone-elses-run",
    )

    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-mcp-locked", forwardedProps={"mcp_servers": []}),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    assert response.json()["queued"]

    session = await Session.objects.aget(thread_id="t-mcp-locked")
    assert session.mcp_overrides == {"b": "on"}
    await user.adelete()


# ---------------------------------------------------------------------------
# GET /chat/stream — SSE replay + tail of a run's relay stream
# ---------------------------------------------------------------------------


async def _seed_run_events(fake_redis, thread_id, run_id, payloads, *, end=True):
    from sessions.live.relay import RunRelay

    run_relay = RunRelay(thread_id, run_id)
    for p in payloads:
        await run_relay.publish_event(p)
    if end:
        await run_relay.publish_end()


@pytest.mark.django_db(transaction=True)
async def test_stream_serves_a_reader_of_the_sessions_repository(client: TestAsyncClient, authed, fake_redis):
    from asgiref.sync import sync_to_async

    from tests.unit_tests.sessions.conftest import grant_read_access

    _, raw, user = authed
    owner = await User.objects.acreate_user(username="stream-owner", email="so@example.com", password="x")  # noqa: S106
    await Session.objects.acreate(
        origin=SessionOrigin.API_JOB, thread_id="t-s0", user=owner, repo_id="group/project", ref="main"
    )
    await _seed_run_events(fake_redis, "t-s0", "r-1", ['{"type":"RUN_STARTED"}'])
    url = "/chat/stream?thread_id=t-s0&run_id=r-1"

    denied = await client.get(url, headers=_auth_headers(raw))
    await sync_to_async(grant_read_access)(user, "group/project")
    served = await client.get(url, headers=_auth_headers(raw))

    assert denied.status_code == 404
    assert served.status_code == 200
    assert served["Content-Type"] == "text/event-stream"


@pytest.mark.django_db(transaction=True)
async def test_stream_replays_all_events_and_ends(client: TestAsyncClient, authed, fake_redis):
    _, raw, user = authed
    await Session.objects.acreate(origin=SessionOrigin.CHAT, thread_id="t-s1", user=user, repo_id="a/b", ref="main")
    await _seed_run_events(fake_redis, "t-s1", "r-1", ['{"type":"RUN_STARTED"}', '{"type":"RUN_FINISHED"}'])

    response = await client.get("/chat/stream?thread_id=t-s1&run_id=r-1", headers=_auth_headers(raw))

    assert response.status_code == 200
    assert response["Content-Type"] == "text/event-stream"
    body = response.content.decode()
    assert body.startswith("retry: 2000\n\n")
    assert 'data: {"type":"RUN_STARTED"}' in body
    assert 'data: {"type":"RUN_FINISHED"}' in body
    # every data frame carries a resumable id
    assert "id: 1-0" in body
    assert 'event: end\ndata: {"reason": "finished"}' in body
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_stream_resumes_after_last_event_id(client: TestAsyncClient, authed, fake_redis):
    _, raw, user = authed
    await Session.objects.acreate(origin=SessionOrigin.CHAT, thread_id="t-s2", user=user, repo_id="a/b", ref="main")
    await _seed_run_events(fake_redis, "t-s2", "r-1", ['{"n":1}', '{"n":2}', '{"n":3}'])

    response = await client.get(
        "/chat/stream?thread_id=t-s2&run_id=r-1", headers=_auth_headers(raw, **{"Last-Event-ID": "2-0"})
    )

    body = response.content.decode()
    assert '{"n":1}' not in body
    assert '{"n":2}' not in body
    assert '{"n":3}' in body
    assert 'event: end\ndata: {"reason": "finished"}' in body
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_stream_drains_tail_and_ends_when_slot_released_without_sentinel(
    client: TestAsyncClient, authed, fake_redis
):
    """Writer died after releasing the lock but before the sentinel (or the
    sentinel expired): replay what exists, then synthesize a finished end."""
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-s3", user=user, repo_id="a/b", ref="main", active_run_id=None
    )
    await _seed_run_events(fake_redis, "t-s3", "r-1", ['{"n":1}'], end=False)

    response = await client.get("/chat/stream?thread_id=t-s3&run_id=r-1", headers=_auth_headers(raw))

    body = response.content.decode()
    assert '{"n":1}' in body
    assert 'event: end\ndata: {"reason": "finished"}' in body
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_stream_reports_stale_when_holder_heartbeat_is_dead(client: TestAsyncClient, authed, fake_redis):
    from datetime import timedelta

    from django.utils import timezone

    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-s4", user=user, repo_id="a/b", ref="main", active_run_id="r-1"
    )
    await Session.objects.filter(thread_id="t-s4").aupdate(last_active_at=timezone.now() - timedelta(minutes=31))

    response = await client.get("/chat/stream?thread_id=t-s4&run_id=r-1", headers=_auth_headers(raw))

    body = response.content.decode()
    assert 'event: end\ndata: {"reason": "stale"}' in body
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_stream_rejects_thread_not_owned(client: TestAsyncClient, authed, fake_redis):
    _, raw, user = authed
    other = await User.objects.acreate_user(username="sowner", email="s@example.com", password="x")  # noqa: S106
    await Session.objects.acreate(origin=SessionOrigin.CHAT, thread_id="t-s5", user=other, repo_id="a/b", ref="main")

    response = await client.get("/chat/stream?thread_id=t-s5&run_id=r-1", headers=_auth_headers(raw))

    assert response.status_code == 404
    await user.adelete()
    await other.adelete()


class _ScriptedRedis:
    """Minimal stream client that honors Last-Event-ID and reveals appended
    entries across successive ``xread`` calls, so a test can drive the live-tail
    loop through multiple blocking iterations deterministically. ``reveal`` maps
    an xread call index → entries to make visible *before* serving that call; an
    absent index serves nothing new (the stand-in for a block timeout).

    This is what the shared ``FakeAsyncRedis`` (which returns everything at once)
    cannot do: exercise the loop re-entering with an advanced ``last_id`` while a
    writer is still producing.
    """

    def __init__(self, key: str, reveal: dict[int, list[tuple[str, dict]]]):
        self._key = key
        self._reveal = reveal
        self._visible: list[tuple[str, dict]] = []
        self._calls = 0

    async def xread(self, streams, count=None, block=None):
        await asyncio.sleep(0)
        self._visible.extend(self._reveal.get(self._calls, []))
        self._calls += 1
        last_id = streams[self._key]
        newer = [e for e in self._visible if self._after(e[0], last_id)]
        if count:
            newer = newer[:count]
        return [(self._key, newer)] if newer else []

    @staticmethod
    def _after(entry_id: str, last_id: str) -> bool:
        def parse(i: str) -> tuple[int, int]:
            a, _, b = i.partition("-")
            return (int(a), int(b or 0))

        return parse(entry_id) > parse(last_id)


@pytest.mark.django_db(transaction=True)
async def test_stream_emits_error_frame_when_relay_read_fails(client: TestAsyncClient, authed):
    """A relay/backend error mid-tail must emit an explicit ``error`` end frame
    rather than aborting the response unframed — an unframed abort is
    indistinguishable from a transient drop, so EventSource would reconnect
    forever against a still-broken backend.
    """
    _, raw, user = authed
    await Session.objects.acreate(origin=SessionOrigin.CHAT, thread_id="t-err", user=user, repo_id="a/b", ref="main")
    broken = MagicMock()
    broken.xread = AsyncMock(side_effect=RuntimeError("redis down"))

    with patch("sessions.live.relay.get_redis", return_value=broken):
        response = await client.get("/chat/stream?thread_id=t-err&run_id=r-1", headers=_auth_headers(raw))

    body = response.content.decode()
    assert 'event: end\ndata: {"reason": "error"}' in body
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_stream_emits_keepalive_and_resumes_tail_across_reads(client: TestAsyncClient, authed):
    """Drive the live-tail loop across multiple reads: a data read, a quiet read
    (holder live + fresh → keep-alive), then a final read with new data + the
    sentinel. Proves Last-Event-ID advances (an already-sent event is not
    re-sent) and the keep-alive branch fires — neither is reachable via the
    all-at-once ``FakeAsyncRedis``.
    """
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-live", user=user, repo_id="a/b", ref="main", active_run_id="r-1"
    )
    from sessions.live.relay import RunRelay

    key = RunRelay("t-live", "r-1").events_key
    scripted = _ScriptedRedis(
        key, {0: [("1-0", {"data": '{"n":1}'})], 2: [("2-0", {"data": '{"n":2}'}), ("3-0", {"end": "1"})]}
    )

    with patch("sessions.live.relay.get_redis", return_value=scripted):
        response = await client.get("/chat/stream?thread_id=t-live&run_id=r-1", headers=_auth_headers(raw))

    body = response.content.decode()
    assert body.count('{"n":1}') == 1  # not re-sent after last_id advanced past it
    assert body.count('{"n":2}') == 1
    assert ": keep-alive" in body
    assert 'event: end\ndata: {"reason": "finished"}' in body
    await user.adelete()


class _QuietSlowRedis:
    """``xread`` always times out empty after a short real delay, so the live-tail
    loop iterates (emitting keep-alives) until the duration cap trips against real
    monotonic time — no global clock patching (which would corrupt asyncio's own
    ``loop.time()``).
    """

    async def xread(self, streams, count=None, block=None):
        await asyncio.sleep(0.02)
        return []


@pytest.mark.django_db(transaction=True)
async def test_stream_closes_without_end_frame_at_duration_cap(client: TestAsyncClient, authed):
    """Hitting the duration cap closes the response WITHOUT an end frame (the
    browser reconnects with Last-Event-ID). Assert no terminal frame is emitted
    even though the holder is still live and fresh.
    """
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-cap", user=user, repo_id="a/b", ref="main", active_run_id="r-1"
    )

    with (
        patch("sessions.live.relay.get_redis", return_value=_QuietSlowRedis()),
        patch("chat.api.views.STREAM_MAX_DURATION_S", 0.05),
    ):
        response = await client.get("/chat/stream?thread_id=t-cap&run_id=r-1", headers=_auth_headers(raw))

    body = response.content.decode()
    assert ": keep-alive" in body  # at least one quiet iteration ran before the cap
    assert "event: end" not in body  # cap close is silent on purpose
    await user.adelete()


# ---------------------------------------------------------------------------
# POST /chat/completions — spawn semantics
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_completions_returns_run_handle_json_by_default(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    _, raw, user = authed
    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-json"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )

    assert response.status_code == 200
    assert response.json() == {"run_id": "r-1", "thread_id": "t-json"}
    await asyncio.gather(*captured_runs)
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_an_accepted_turn_is_recorded_before_the_view_answers(client: TestAsyncClient, authed, fake_redis):
    """The session page renders a turn from its ``Run``, so the page the browser loads next already shows it."""
    from django.core.cache import cache

    _, raw, user = authed
    await cache.aclear()
    with patch("chat.api.runner.supervisor.spawn"):
        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId="t-accepted"),
            headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
        )

    assert response.status_code == 200
    run = await Run.objects.aget(session_id="t-accepted")
    assert (run.status, run.trigger_type, run.prompt, run.message_id, run.ref) == (
        RunStatus.RUNNING,
        SessionOrigin.CHAT,
        "hello",
        "m-1",
        "main",
    )
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_completions_streams_inline_for_event_stream_accept(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    """AG-UI protocol compatibility: an Accept: text/event-stream caller still
    gets SSE from the POST itself — but the run executes in the spawned task,
    so this response is just a relay tail."""
    _, raw, user = authed
    # Configure the mock streamer instance so run_to_relay publishes to the
    # same relay key that _run_event_frames reads from.
    patched_streamer.return_value.thread_id = "t-sse"
    patched_streamer.return_value.run_id = "r-1"
    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-sse"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main", "Accept": "text/event-stream"}),
    )

    assert response.status_code == 200
    assert response["Content-Type"] == "text/event-stream"
    body = response.content.decode()
    assert 'event: end\ndata: {"reason": "finished"}' in body
    await asyncio.gather(*captured_runs)
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_completion_invalid_env_header_returns_400_and_no_thread(client: TestAsyncClient, authed):
    """An ``X-Sandbox-Env`` naming an env the user can't use raises ``LookupError``
    from env resolution → 400, before any Session is created or run spawned."""
    from django.core.cache import cache

    _, raw, user = authed
    # The per-user job throttle keys on the (constant) test user, so completion
    # POSTs share one bucket across the file — reset it so this test isn't throttled.
    await cache.aclear()
    with patch("sessions.admission.resolve_env_for_user", new=AsyncMock(side_effect=LookupError("unknown env"))):
        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId="t-badenv"),
            headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main", "X-Sandbox-Env": "nope"}),
        )

    assert response.status_code == 400
    assert not await Session.objects.filter(thread_id="t-badenv").aexists()
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_completion_no_resolvable_model_returns_400(client: TestAsyncClient, authed, fake_redis):
    """The submit-time model gate: when no agent model can be resolved (client sent
    no override and no system default exists), ``ensure_agent_model_available``
    raises → 400 rather than exploding mid-stream."""
    from django.core.cache import cache

    from automation.agent.validators import AgentOverrideError

    _, raw, user = authed
    await cache.aclear()  # isolate from the shared per-user job-throttle bucket
    with patch(
        "chat.api.views.ensure_agent_model_available", side_effect=AgentOverrideError("no agent model configured")
    ):
        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId="t-nomodel"),
            headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
        )

    assert response.status_code == 400
    await user.adelete()


# ---------------------------------------------------------------------------
# POST /chat/cancel
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_cancel_sets_flag_and_reports_local_miss(client: TestAsyncClient, authed, fake_redis):
    from sessions.live.relay import RunRelay

    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-c1", user=user, repo_id="a/b", ref="main", active_run_id="r-9"
    )

    response = await client.post(
        "/chat/cancel", json={"thread_id": "t-c1", "run_id": "r-9"}, headers=_auth_headers(raw)
    )

    assert response.status_code == 200
    assert response.json() == {"cancelled": True, "local": False}
    assert await RunRelay("t-c1", "r-9").cancel_requested() is True
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_cancel_stops_a_background_run_of_a_session_the_caller_owns(client: TestAsyncClient, authed, fake_redis):
    from asgiref.sync import sync_to_async
    from sessions.live.relay import RunRelay

    from tests.unit_tests.sessions.conftest import make_task_result

    _, raw, user = authed
    session = await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-bg", user=user, repo_id="a/b", ref="main"
    )
    task = await sync_to_async(make_task_result)(status="RUNNING")
    run = await Run.objects.acreate(
        session=session, trigger_type=SessionOrigin.PIPELINE_WEBHOOK, repo_id="a/b", status=RunStatus.RUNNING,
        task_result=task,
    )  # fmt: skip
    await Session.objects.filter(pk="t-bg").aupdate(active_run_id=str(run.pk))

    response = await client.post(
        "/chat/cancel", json={"thread_id": "t-bg", "run_id": str(run.pk)}, headers=_auth_headers(raw)
    )

    assert response.json() == {"cancelled": True, "local": False}
    await run.arefresh_from_db()
    assert run.cancel_requested_at is not None
    assert await RunRelay("t-bg", str(run.pk)).cancel_requested() is False
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_cancel_ends_a_background_run_whose_worker_stopped_heartbeating(
    client: TestAsyncClient, authed, fake_redis
):
    from datetime import timedelta

    from asgiref.sync import sync_to_async

    from tests.unit_tests.sessions.conftest import hold_slot

    _, raw, user = authed
    session = await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-dead", user=user, repo_id="a/b", ref="main"
    )
    run = await Run.objects.acreate(
        session=session, trigger_type=SessionOrigin.PIPELINE_WEBHOOK, repo_id="a/b", status=RunStatus.RUNNING
    )
    await sync_to_async(hold_slot)(run, silent_for=timedelta(minutes=10))

    response = await client.post(
        "/chat/cancel", json={"thread_id": "t-dead", "run_id": str(run.pk)}, headers=_auth_headers(raw)
    )

    assert response.json() == {"cancelled": True, "local": False}
    await run.arefresh_from_db()
    assert run.is_cancelled
    assert (await Session.objects.aget(pk="t-dead")).active_run_id is None
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_cancel_rejects_run_not_in_flight(client: TestAsyncClient, authed, fake_redis):
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-c2", user=user, repo_id="a/b", ref="main", active_run_id="r-current"
    )

    response = await client.post(
        "/chat/cancel", json={"thread_id": "t-c2", "run_id": "r-stale"}, headers=_auth_headers(raw)
    )

    assert response.status_code == 409
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_cancel_rejects_foreign_thread(client: TestAsyncClient, authed, fake_redis):
    _, raw, user = authed
    other = await User.objects.acreate_user(username="cowner", email="c@example.com", password="x")  # noqa: S106
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-c3", user=other, repo_id="a/b", ref="main", active_run_id="r-1"
    )

    response = await client.post(
        "/chat/cancel", json={"thread_id": "t-c3", "run_id": "r-1"}, headers=_auth_headers(raw)
    )

    assert response.status_code == 404
    await user.adelete()
    await other.adelete()


@pytest.mark.django_db(transaction=True)
async def test_completion_releases_slot_when_spawn_rejects_run_id(
    client: TestAsyncClient, authed, fake_redis, patched_streamer
):
    """A client-reused run_id already live in this process's registry makes ``spawn``
    raise RuntimeError. ``try_claim`` (keyed per-thread) has already claimed this thread's
    slot, so the view must release it and return 409 — otherwise the collision wedges the
    session until stale takeover."""
    from django.core.cache import cache

    _, raw, user = authed
    await cache.aclear()  # isolate from the shared per-user job-throttle bucket
    with patch("chat.api.runner.supervisor.spawn", side_effect=RuntimeError("already live for run_id=r-1")):
        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId="t-spawnfail"),
            headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
        )

    assert response.status_code == 409
    # The slot claimed by try_claim must be released, not left dangling.
    assert await active_holder("t-spawnfail") is None
    assert not await Run.objects.filter(session_id="t-spawnfail").aexists()
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_a_turn_that_could_not_start_frees_the_slot_when_putting_back_its_events_fails(
    client: TestAsyncClient, authed, fake_redis, patched_streamer, real_chat_inbox, caplog
):
    from django.core.cache import cache

    _, raw, user = authed
    await cache.aclear()
    with (
        patch("chat.api.runner.supervisor.spawn", side_effect=RuntimeError("already live for run_id=r-1")),
        patch.object(ChatClaim, "arelease", side_effect=RuntimeError("db down")),
        caplog.at_level("ERROR", logger="daiv.chat"),
    ):
        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId="t-spawnfail"),
            headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
        )

    assert response.status_code == 409
    assert await active_holder("t-spawnfail") is None
    assert caplog.records[-1].exc_info is not None
    await user.adelete()


async def _remembered_event(user, thread_id: str) -> InboxEvent:
    session = await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id=thread_id, user=user, repo_id="a/b", ref="main"
    )
    return await amake_event(session, EventKind.MR_MERGED, merge_request_iid=3)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("withdraw_fails", [False, True], ids=["withdrawn", "withdraw-failed"])
async def test_a_turn_that_could_not_start_puts_back_the_events_it_took(
    client: TestAsyncClient, authed, fake_redis, patched_streamer, real_chat_inbox, withdraw_fails
):
    from django.core.cache import cache

    _, raw, user = authed
    await cache.aclear()
    remembered = await _remembered_event(user, "t-spawnfail")

    with (
        patch("chat.api.runner.supervisor.spawn", side_effect=RuntimeError("already live for run_id=r-1")),
        patch("chat.api.views.RunEnd.awithdraw", side_effect=RuntimeError("db down"))
        if withdraw_fails
        else nullcontext(),
    ):
        response = await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId="t-spawnfail"),
            headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
        )

    assert response.status_code == 409
    assert await active_holder("t-spawnfail") is None
    remembered = await InboxEvent.objects.aget(pk=remembered.pk)
    assert (remembered.state, remembered.claim_token) == ("pending", "")
    await user.adelete()


@pytest.mark.django_db(transaction=True)
async def test_a_turn_whose_run_cannot_be_recorded_frees_the_slot_and_puts_back_its_events(
    client: TestAsyncClient, authed, fake_redis, real_chat_inbox
):
    from django.core.cache import cache

    _, raw, user = authed
    await cache.aclear()
    remembered = await _remembered_event(user, "t-norecord")

    with (
        patch("chat.api.views.start_chat_run", side_effect=RuntimeError("db down")),
        pytest.raises(RuntimeError, match="db down"),
    ):
        await client.post(
            "/chat/completions",
            json=_run_agent_input(threadId="t-norecord"),
            headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
        )

    assert await active_holder("t-norecord") is None
    remembered = await InboxEvent.objects.aget(pk=remembered.pk)
    assert (remembered.state, remembered.claim_token) == ("pending", "")
    await user.adelete()


# ---------------------------------------------------------------------------
# GET /chat/sent-message — what became of a message whose answer was lost
# ---------------------------------------------------------------------------


async def _ask_about(client, raw: str, thread_id: str, message_id: str):
    return await client.get(
        f"/chat/sent-message?thread_id={thread_id}&message_id={message_id}", headers=_auth_headers(raw)
    )


@pytest.mark.django_db(transaction=True)
async def test_a_first_message_is_found_once_its_run_started(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer
):
    _, raw, _user = authed
    before = await _ask_about(client, raw, "t-lost", "m-1")
    await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-lost"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    after = await _ask_about(client, raw, "t-lost", "m-1")
    other = await _ask_about(client, raw, "t-lost", "m-2")
    await asyncio.gather(*captured_runs)

    assert (before.status_code, other.status_code) == (404, 404)
    assert (after.status_code, after.json()) == (200, {})


@pytest.mark.django_db(transaction=True)
async def test_a_queued_message_is_found_as_it_was_answered(client: TestAsyncClient, authed):
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT, thread_id="t-busy", user=user, repo_id="a/b", ref="main", active_run_id="r-existing"
    )
    answered = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId="t-busy"),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )

    found = await _ask_about(client, raw, "t-busy", "m-1")

    assert (found.status_code, found.json()) == (200, {"queued": answered.json()["queued"]})


@pytest.mark.django_db(transaction=True)
async def test_another_users_message_and_a_blank_id_are_not_found(client: TestAsyncClient, authed):
    _, raw, user = authed
    other = await User.objects.acreate_user(username="sent-other", email="sent-other@example.com")
    for thread_id, owner, message_id in [("t-theirs", other, "m-1"), ("t-mine", user, "")]:
        session = await Session.objects.acreate(
            origin=SessionOrigin.CHAT, thread_id=thread_id, user=owner, repo_id="a/b", ref="main"
        )
        await Run.objects.acreate(
            session=session, trigger_type=SessionOrigin.CHAT, repo_id="a/b", ref="main", message_id=message_id
        )

    theirs = await _ask_about(client, raw, "t-theirs", "m-1")
    blank = await _ask_about(client, raw, "t-mine", "")

    assert (theirs.status_code, blank.status_code) == (404, 422)


# ---------------------------------------------------------------------------
# GET /chat/spend — session spend refresh
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
async def test_spend_route_returns_the_aggregated_runs(client: TestAsyncClient, authed):
    _key, raw, user = authed
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.CHAT, repo_id="group/project", ref="main", user=user
    )
    await Run.objects.acreate(
        session=session,
        trigger_type=SessionOrigin.CHAT,
        status=RunStatus.SUCCESSFUL,
        repo_id="group/project",
        ref="main",
        input_tokens=100,
        output_tokens=10,
        total_tokens=110,
        usage_by_model={"m1": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110, "cost_usd": "0.05"}},
    )

    resp = await client.get(f"/chat/spend?thread_id={session.thread_id}", headers=_auth_headers(raw))

    assert resp.status_code == 200
    data = resp.json()
    assert data["turns"] == 1
    assert data["cost_usd"] == "0.05"
    assert data["by_model"][0]["model"] == "m1"


@pytest.mark.django_db(transaction=True)
async def test_spend_route_404s_another_users_session(client: TestAsyncClient, authed):
    """``visible_to`` is the guard — the same one SessionDetailView uses. The router's
    auth (``[AuthBearer(), django_auth]``) authenticates but does not authorize."""
    _key, raw, _user = authed
    other = await User.objects.acreate_user(
        username="spend-other",
        email="spend-other@example.com",
        password="x",  # noqa: S106
    )
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.CHAT, repo_id="group/project", ref="main", user=other
    )

    resp = await client.get(f"/chat/spend?thread_id={session.thread_id}", headers=_auth_headers(raw))

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# A service account's session, answered by its subscribers
# ---------------------------------------------------------------------------

WEB_SHOP = "acme/web-shop"


@pytest.fixture
def real_run_access():
    with patch("sessions.admission.assert_can_run", new=assert_can_run), patch("codebase.authorization._enqueue_sync"):
        yield


async def _rt_thread(service_account, *, submodule: str = "") -> Session:
    session = await Session.objects.acreate(
        origin=SessionOrigin.MCP_JOB, thread_id=str(uuid.uuid4()), user=service_account, repo_id=WEB_SHOP, ref="main"
    )
    await Run.objects.acreate(
        session=session,
        trigger_type=SessionOrigin.MCP_JOB,
        repo_id=WEB_SHOP,
        user=service_account,
        status=RunStatus.WAITING_INPUT,
    )
    if submodule:
        await SessionSubmodule.objects.acreate(
            session=session, root_repo_id=WEB_SHOP, parent_repo_id=WEB_SHOP, path="lib", repo_id=submodule
        )
    return session


async def _person(service_account, username: str, *, level: str = "", subscribed: bool = False) -> tuple[User, str]:
    user = await User.objects.acreate_user(username=username, email=f"{username}@example.com", password="x")  # noqa: S106
    if level:
        await sync_to_async(grant_access)(user, WEB_SHOP, level)
    await sync_to_async(subscribe)(service_account, WEB_SHOP, *([user] if subscribed else []))
    _key, raw = await APIKey.objects.create_key(user=user, name="Test")
    return user, raw


async def _answer(client: TestAsyncClient, raw: str, session: Session):
    return await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId=session.thread_id),
        headers=_auth_headers(raw, **{"X-Repo-ID": WEB_SHOP, "X-Ref": "main"}),
    )


@pytest.mark.django_db(transaction=True)
async def test_a_subscriber_who_writes_it_answers_a_service_account_s_session_as_themselves(
    client: TestAsyncClient, service_account, platform, real_run_access, fake_redis, captured_runs, patched_streamer
):
    from django.core.cache import cache

    from core.api.throttling import JobsRateThrottle

    await cache.aclear()
    carla, raw = await _person(service_account, "carla", level="write", subscribed=True)
    session = await _rt_thread(service_account)

    response = await _answer(client, raw, session)

    assert response.status_code == 200
    await asyncio.gather(*captured_runs)
    run = await Run.objects.filter(session=session).exclude(user=service_account).aget()
    assert run.user_id == carla.pk
    assert SpendRecord.person_fields(run)["user_id"] == carla.pk
    assert patched_streamer.call_args.kwargs["user_id"] == carla.pk
    throttle = JobsRateThrottle()
    assert await cache.aget(throttle.get_cache_key(SimpleNamespace(auth=carla)))
    assert await cache.aget(throttle.get_cache_key(SimpleNamespace(auth=service_account))) is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("level", "subscribed", "submodule", "status"),
    [
        pytest.param("read", True, "", 404, id="read-only-subscriber"),
        pytest.param("read", False, "", 404, id="reader"),
        pytest.param("write", False, "", 403, id="writer-not-subscribed"),
        pytest.param("write", True, "acme/lib", 403, id="subscriber-blind-to-a-submodule"),
    ],
)
async def test_who_can_t_answer_it_is_refused_without_a_run(
    client: TestAsyncClient,
    service_account,
    platform,
    real_run_access,
    fake_redis,
    captured_runs,
    patched_streamer,
    level,
    subscribed,
    submodule,
    status,
):
    from django.core.cache import cache

    await cache.aclear()
    _user, raw = await _person(service_account, "viewer", level=level, subscribed=subscribed)
    session = await _rt_thread(service_account, submodule=submodule)

    response = await _answer(client, raw, session)

    assert response.status_code == status
    assert captured_runs == []
    assert await Run.objects.filter(session=session).acount() == 1


@pytest.mark.django_db(transaction=True)
async def test_a_service_account_neither_answers_nor_stops_a_thread_it_only_ran_in(
    client: TestAsyncClient, service_account, platform, real_run_access, fake_redis, captured_runs, patched_streamer
):
    from django.core.cache import cache

    await cache.aclear()
    await RepositoryCatalog.objects.acreate(provider=platform, slug=WEB_SHOP, synced_at=timezone.now())
    await sync_to_async(subscribe)(service_account, WEB_SHOP)
    _key, raw = await APIKey.objects.create_key(user=service_account, name="RT key")
    session = await _rt_thread(service_account)
    await Session.objects.filter(pk=session.pk).aupdate(user=None)

    answered = await _answer(client, raw, session)
    await Session.objects.filter(pk=session.pk).aupdate(active_run_id="r-9")
    stopped = await client.post(
        "/chat/cancel", json={"thread_id": session.thread_id, "run_id": "r-9"}, headers=_auth_headers(raw)
    )

    assert (answered.status_code, stopped.status_code) == (403, 404)
    assert captured_runs == []
    assert await Run.objects.filter(session=session).acount() == 1
    assert (await Session.objects.aget(pk=session.pk)).active_run_id == "r-9"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("level", "status"), [("write", 200), ("read", 404)])
async def test_a_subscriber_stops_its_run_only_while_they_write_it(
    client: TestAsyncClient, service_account, real_run_access, fake_redis, level, status
):
    _user, raw = await _person(service_account, "viewer", level=level, subscribed=True)
    session = await _rt_thread(service_account)
    await Session.objects.filter(pk=session.pk).aupdate(active_run_id="r-9")

    response = await client.post(
        "/chat/cancel", json={"thread_id": session.thread_id, "run_id": "r-9"}, headers=_auth_headers(raw)
    )

    assert response.status_code == status


@pytest.fixture
async def member_plugins(authed):
    """The caller's two plugins: ``always``, active, and ``picked``, on demand."""
    _, _, user = authed
    await sync_to_async(install)(user, plugin_json(name="always"))
    await sync_to_async(install)(user, plugin_json(name="picked"), status="on-demand")


async def _send(client: TestAsyncClient, raw: str, thread_id: str, captured_runs: list, **forwarded) -> Any:
    from django.core.cache import cache

    await cache.aclear()  # isolate from the shared per-user job-throttle bucket
    response = await client.post(
        "/chat/completions",
        json=_run_agent_input(threadId=thread_id, forwardedProps=forwarded),
        headers=_auth_headers(raw, **{"X-Repo-ID": "a/b", "X-Ref": "main"}),
    )
    await asyncio.gather(*captured_runs)
    return response


@pytest.mark.django_db(transaction=True)
async def test_a_first_turn_stores_its_plugin_switches_beside_its_servers(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer, ondemand_global_mcp, member_plugins
):
    _, raw, _ = authed
    switches = {"always": False, "picked": True, "b": True}

    response = await _send(client, raw, "t-plugins", captured_runs, plugins=switches, mcp_servers=["b"])

    assert response.status_code == 200
    session = await Session.objects.aget(thread_id="t-plugins")
    assert (session.plugin_overrides, session.mcp_overrides) == ({"always": "off", "picked": "on"}, {"b": "on"})
    assert patched_streamer.call_args.kwargs["plugin_overrides"] == {"always": "off", "picked": "on"}


@pytest.mark.django_db(transaction=True)
async def test_a_later_turn_changes_only_the_switches_it_sends(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer, member_plugins
):
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT,
        thread_id="t-plugins",
        user=user,
        repo_id="a/b",
        ref="main",
        mcp_overrides={"b": "off"},
        plugin_overrides={"always": "off"},
    )

    async def after(**forwarded) -> tuple[dict, dict]:
        await Session.objects.filter(thread_id="t-plugins").aupdate(active_run_id=None)
        assert (await _send(client, raw, "t-plugins", captured_runs, **forwarded)).status_code == 200
        session = await Session.objects.aget(thread_id="t-plugins")
        assert patched_streamer.call_args.kwargs["plugin_overrides"] == session.plugin_overrides
        return session.plugin_overrides, session.mcp_overrides

    assert await after() == ({"always": "off"}, {"b": "off"})
    assert await after(plugins={"always": True, "picked": True}) == ({"picked": "on"}, {"b": "off"})


@pytest.mark.django_db(transaction=True)
async def test_a_turn_keeps_the_stored_switches_of_plugins_its_page_never_listed(
    client: TestAsyncClient, authed, fake_redis, captured_runs, patched_streamer, member_plugins
):
    _, raw, user = authed
    await sync_to_async(install)(user, plugin_json(name="paused"), status="disabled")
    await sync_to_async(install)(user, plugin_json(name="new"))
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT,
        thread_id="t-plugins",
        user=user,
        repo_id="a/b",
        ref="main",
        plugin_overrides={"paused": "off"},
    )

    response = await _send(client, raw, "t-plugins", captured_runs, plugins={"always": False, "picked": False})

    assert response.status_code == 200
    session = await Session.objects.aget(thread_id="t-plugins")
    assert session.plugin_overrides == {"paused": "off", "always": "off"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("value", [123, "devkit", ["devkit"], {"devkit": "on"}, {"devkit": None}, {"": True}])
async def test_malformed_plugin_switches_start_no_run(client: TestAsyncClient, authed, patched_streamer, value):
    _, raw, _ = authed

    response = await _send(client, raw, "t-plugins-bad", [], plugins=value)

    assert response.status_code == 400
    assert not await Session.objects.filter(thread_id="t-plugins-bad").aexists()
    patched_streamer.assert_not_called()


@pytest.mark.django_db(transaction=True)
async def test_a_message_sent_during_a_run_keeps_its_plugin_switches_for_the_next(
    client: TestAsyncClient, authed, fake_redis, patched_streamer, member_plugins
):
    _, raw, user = authed
    await Session.objects.acreate(
        origin=SessionOrigin.CHAT,
        thread_id="t-plugins-busy",
        user=user,
        repo_id="a/b",
        ref="main",
        active_run_id="someone-elses-run",
    )

    response = await _send(client, raw, "t-plugins-busy", [], plugins={"always": False, "picked": False})

    assert response.json()["queued"]
    assert (await Session.objects.aget(thread_id="t-plugins-busy")).plugin_overrides == {}
    event = await InboxEvent.objects.aget(session_id="t-plugins-busy")
    assert event.payload["plugin_overrides"] == {"always": "off"}
    assert "mcp_overrides" not in event.payload
