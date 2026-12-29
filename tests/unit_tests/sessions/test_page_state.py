from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, Mock, call, patch

from django.urls import reverse
from django.utils import timezone

import pytest
from asgiref.sync import sync_to_async
from gitlab.exceptions import GitlabError
from langchain_core.messages import AIMessage, HumanMessage
from sessions.hydration import HydratedThread
from sessions.models import (
    MergeRequestOwnership,
    Run,
    RunStatus,
    Session,
    SessionOrigin,
    SessionRepository,
    SessionSubmodule,
)
from sessions.page_state import aload_session_state, turns_payload
from skills.models import Skill, SkillInvocation, SkillScope

from codebase.authorization import runnable_repo_ids
from codebase.models import RepositoryCatalog, ServiceAccountRepository

MERGE_REQUEST = {
    "id": 5,
    "url": "https://example.com/mr/5",
    "title": "Fix",
    "draft": False,
    "source_branch": "daiv/fix",
    "target_branch": "main",
    "working_branch": "daiv/fix",
}


async def _session(user, *, in_flight: bool) -> Session:
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="group/project", ref="feature", user=user
    )
    status = RunStatus.RUNNING if in_flight else RunStatus.SUCCESSFUL
    run = await Run.objects.acreate(
        session=session, trigger_type=SessionOrigin.UI_JOB, repo_id=session.repo_id, status=status
    )
    if in_flight:
        session.active_run_id = str(run.pk)
        await session.asave(update_fields=["active_run_id"])
    return session


def _hydration(merge_request=None):
    return AsyncMock(return_value=HydratedThread([], False, merge_request, None, None))


@pytest.mark.django_db(transaction=True)
async def test_the_revision_is_read_before_the_state_is_built(member_user):
    session = await _session(member_user, in_flight=False)
    order = Mock()
    order.attach_mock(AsyncMock(return_value=7), "revision")
    order.attach_mock(_hydration(), "hydrate")

    with (
        patch("sessions.page_state.aread_session_revision", order.revision),
        patch("sessions.page_state.ahydrate_thread", order.hydrate),
        patch("sessions.repo_state.aget_existing_mr_payload", AsyncMock(return_value=None)),
    ):
        state = await aload_session_state(session, member_user, always_look_up_merge_request=False)

    assert order.mock_calls == [call.revision(session.thread_id), call.hydrate(session.thread_id)]
    assert state.revision == 7


@pytest.mark.django_db(transaction=True)
async def test_a_personal_skill_links_only_for_a_viewer_who_may_open_it(member_user, other_user):
    session = await _session(member_user, in_flight=False)
    skill = await Skill.objects.acreate(
        name="notes", scope=SkillScope.USER, user=member_user, size_bytes=1, file_count=1
    )
    await SkillInvocation.objects.acreate(
        name="notes",
        source="personal",
        repo_slug=session.repo_id,
        thread_id=session.thread_id,
        tool_call_id="t1",
        skill=skill,
    )
    call_skill = AIMessage(content="", tool_calls=[{"id": "t1", "name": "skill", "args": {"skill": "notes"}}])
    hydrated = HydratedThread([HumanMessage(content="hi"), call_skill], False, None, None, None)

    async def links(viewer) -> list[str | None]:
        with (
            patch("sessions.page_state.ahydrate_thread", AsyncMock(return_value=hydrated)),
            patch("sessions.repo_state.aget_existing_mr_payload", AsyncMock(return_value=None)),
        ):
            state = await aload_session_state(session, viewer, always_look_up_merge_request=False)
        segments = [segment for turn in state.turns for segment in turn["segments"]]
        return [segment.get("skill_url") for segment in segments if segment.get("name") == "skill"]

    assert await links(member_user) == [reverse("skills:detail", kwargs={"pk": skill.pk})]
    assert await links(other_user) == [None]


@pytest.mark.django_db(transaction=True)
async def test_a_routine_fetch_does_not_ask_the_platform_while_in_flight(member_user):
    session = await _session(member_user, in_flight=True)
    lookup = AsyncMock(return_value=MERGE_REQUEST)

    with (
        patch("sessions.page_state.ahydrate_thread", _hydration()),
        patch("sessions.repo_state.aget_existing_mr_payload", lookup),
    ):
        state = await aload_session_state(session, member_user, always_look_up_merge_request=False)

    lookup.assert_not_awaited()
    assert state.activity.in_flight is True
    assert (state.merge_request, state.thread_ref) == (None, "feature")


@pytest.mark.django_db(transaction=True)
async def test_the_branch_of_a_session_on_a_fork_merge_request_is_its_target(member_user):
    session = await _session(member_user, in_flight=False)
    fork = {**MERGE_REQUEST, "source_branch": "patch-1", "working_branch": "main"}

    with patch("sessions.page_state.ahydrate_thread", _hydration(fork)):
        state = await aload_session_state(session, member_user, always_look_up_merge_request=False)

    assert state.thread_ref == "main"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("merged", "thread_ref"), [(True, ""), (False, "daiv/fix")])
async def test_a_session_that_left_a_merged_branch_is_on_its_own(member_user, merged, thread_ref):
    session = await _session(member_user, in_flight=False)
    await Session.objects.filter(pk=session.pk).aupdate(ref="")
    await MergeRequestOwnership.objects.acreate(
        repo_id="group/project", merge_request_iid=5, session=session, source_branch="daiv/fix", merged=merged,
        closed_at=timezone.now(),
    )  # fmt: skip

    with patch("sessions.page_state.ahydrate_thread", _hydration(MERGE_REQUEST)):
        state = await aload_session_state(session, member_user, always_look_up_merge_request=False)

    assert (state.merge_request, state.thread_ref) == (MERGE_REQUEST, thread_ref)


@pytest.mark.django_db(transaction=True)
async def test_a_settled_fetch_does_look_up_the_merge_request(member_user):
    session = await _session(member_user, in_flight=False)
    lookup = AsyncMock(return_value=MERGE_REQUEST)

    with (
        patch("sessions.page_state.ahydrate_thread", _hydration()),
        patch("sessions.repo_state.aget_existing_mr_payload", lookup),
    ):
        state = await aload_session_state(session, member_user, always_look_up_merge_request=False)

    lookup.assert_awaited_once_with("group/project", "feature")
    assert (state.merge_request, state.thread_ref) == (MERGE_REQUEST, "daiv/fix")


@pytest.mark.django_db(transaction=True)
async def test_the_render_always_looks_it_up(member_user):
    session = await _session(member_user, in_flight=True)
    lookup = AsyncMock(return_value=MERGE_REQUEST)

    with (
        patch("sessions.page_state.ahydrate_thread", _hydration()),
        patch("sessions.repo_state.aget_existing_mr_payload", lookup),
    ):
        state = await aload_session_state(session, member_user, always_look_up_merge_request=True)

    lookup.assert_awaited_once_with("group/project", "feature")
    assert state.merge_request == MERGE_REQUEST


@pytest.mark.django_db(transaction=True)
async def test_settled_fetches_within_a_minute_ask_the_platform_once(member_user):
    session = await _session(member_user, in_flight=False)
    lookup = AsyncMock(return_value=None)

    with (
        patch("sessions.page_state.ahydrate_thread", _hydration()),
        patch("sessions.repo_state.aget_existing_mr_payload", lookup),
    ):
        first = await aload_session_state(session, member_user, always_look_up_merge_request=False)
        second = await aload_session_state(session, member_user, always_look_up_merge_request=False)

    lookup.assert_awaited_once_with("group/project", "feature")
    assert "merge_request" in turns_payload(first, session)
    assert turns_payload(second, session)["merge_request"] is None


@pytest.mark.django_db(transaction=True)
async def test_renders_and_fetches_within_a_minute_share_one_lookup(member_user):
    session = await _session(member_user, in_flight=False)
    lookup = AsyncMock(side_effect=[MERGE_REQUEST, None])

    with (
        patch("sessions.page_state.ahydrate_thread", _hydration()),
        patch("sessions.repo_state.aget_existing_mr_payload", lookup),
    ):
        fetched = await aload_session_state(session, member_user, always_look_up_merge_request=False)
        rendered = await aload_session_state(session, member_user, always_look_up_merge_request=True)
        rerendered = await aload_session_state(session, member_user, always_look_up_merge_request=True)

    lookup.assert_awaited_once_with("group/project", "feature")
    assert fetched.merge_request == rendered.merge_request == rerendered.merge_request == MERGE_REQUEST


@pytest.mark.django_db(transaction=True)
async def test_a_failed_lookup_is_not_cached_and_leaves_the_merge_request_out(member_user):
    session = await _session(member_user, in_flight=False)
    lookup = AsyncMock(side_effect=[GitlabError("api 500"), MERGE_REQUEST])

    with (
        patch("sessions.page_state.ahydrate_thread", _hydration()),
        patch("sessions.repo_state.aget_existing_mr_payload", lookup),
    ):
        failed = await aload_session_state(session, member_user, always_look_up_merge_request=False)
        retried = await aload_session_state(session, member_user, always_look_up_merge_request=False)

    assert "merge_request" not in turns_payload(failed, session)
    assert failed.thread_ref == "feature"
    assert turns_payload(retried, session)["merge_request"] == MERGE_REQUEST
    assert lookup.await_count == 2


@pytest.mark.django_db(transaction=True)
async def test_the_checkpointed_merge_request_needs_no_lookup(member_user):
    session = await _session(member_user, in_flight=False)
    lookup = AsyncMock(return_value=None)

    with (
        patch("sessions.page_state.ahydrate_thread", _hydration(MERGE_REQUEST)),
        patch("sessions.repo_state.aget_existing_mr_payload", lookup),
    ):
        state = await aload_session_state(session, member_user, always_look_up_merge_request=True)

    lookup.assert_not_awaited()
    assert state.merge_request == MERGE_REQUEST


@pytest.mark.django_db(transaction=True)
async def test_the_retry_follows_the_run_access_the_state_reports(member_user):
    session = await _session(member_user, in_flight=False)
    await Run.objects.acreate(
        session=session,
        trigger_type=SessionOrigin.UI_JOB,
        repo_id=session.repo_id,
        status=RunStatus.FAILED,
        prompt="fix it",
    )

    with (
        patch("sessions.page_state.ahydrate_thread", _hydration()),
        patch("sessions.repo_state.aget_existing_mr_payload", AsyncMock(return_value=None)),
        patch("sessions.page_state.runnable_repo_ids", Mock(return_value=set())),
    ):
        state = await aload_session_state(session, member_user, always_look_up_merge_request=False)

    assert state.can_act is False
    assert state.header["latest_run"]["retry"] == ""


@pytest.mark.django_db(transaction=True)
async def test_a_row_change_that_lands_with_the_revision_is_in_the_state(member_user):
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()),
        origin=SessionOrigin.UI_JOB,
        repo_id="group/project",
        ref="feature",
        user=member_user,
        last_active_at=timezone.now() - timedelta(days=1),
    )
    run = await Run.objects.acreate(
        session=session, trigger_type=SessionOrigin.UI_JOB, repo_id=session.repo_id, status=RunStatus.RUNNING
    )

    async def claim_then_read(thread_id):
        await Session.objects.filter(pk=thread_id).aupdate(
            active_run_id=str(run.pk), last_active_at=timezone.now(), title="Renamed", ref="daiv/fix"
        )
        return 8

    with (
        patch("sessions.page_state.aread_session_revision", AsyncMock(side_effect=claim_then_read)),
        patch("sessions.page_state.ahydrate_thread", _hydration()),
        patch("sessions.repo_state.aget_existing_mr_payload", AsyncMock(return_value=None)),
    ):
        state = await aload_session_state(session, member_user, always_look_up_merge_request=False)

    assert state.live_run is not None
    assert state.live_run.id == str(run.pk)
    payload = turns_payload(state, session)
    assert (payload["active"], payload["thread_ref"], payload["title"]) == (True, "daiv/fix", "Renamed")


@pytest.mark.django_db(transaction=True)
async def test_the_payload_names_the_model_a_first_run_pinned_meanwhile(member_user):
    session = await _session(member_user, in_flight=True)
    await Session.objects.filter(pk=session.pk).aupdate(
        agent_model="openrouter:z-ai/glm-5.4", agent_thinking_level="xhigh"
    )

    with (
        patch("sessions.page_state.ahydrate_thread", _hydration()),
        patch("sessions.repo_state.aget_existing_mr_payload", AsyncMock(return_value=None)),
    ):
        state = await aload_session_state(session, member_user, always_look_up_merge_request=False)

    payload = turns_payload(state, session)
    assert (payload["agent_model"], payload["agent_thinking_level"]) == ("glm-5.4", "Extra high")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("in_flight", "banner"), [(False, True), (True, False)])
async def test_the_payload_says_whether_a_render_would_show_the_expired_banner(member_user, in_flight, banner):
    """A run going on an expired session leaves the banner while the checkpoint is still missing."""
    session = await _session(member_user, in_flight=in_flight)
    expired = AsyncMock(return_value=HydratedThread([], True, None, None, None))

    with (
        patch("sessions.page_state.ahydrate_thread", expired),
        patch("sessions.repo_state.aget_existing_mr_payload", AsyncMock(return_value=None)),
    ):
        state = await aload_session_state(session, member_user, always_look_up_merge_request=False)

    payload = turns_payload(state, session)
    assert (payload["expired"], payload["expired_banner"]) == (True, banner)


@pytest.mark.django_db(transaction=True)
async def test_the_payload_says_whether_the_session_is_archived(member_user):
    session = await _session(member_user, in_flight=False)

    async def archived():
        with (
            patch("sessions.page_state.ahydrate_thread", _hydration()),
            patch("sessions.repo_state.aget_existing_mr_payload", AsyncMock(return_value=None)),
        ):
            state = await aload_session_state(session, member_user, always_look_up_merge_request=False)
        return turns_payload(state, session)["archived"]

    before = await archived()
    await Session.objects.filter(pk=session.pk).aupdate(archived_at=timezone.now())

    assert (before, await archived()) == (False, True)


@pytest.mark.django_db(transaction=True)
async def test_the_payload_carries_what_a_turn_did_to_each_repository(member_user):
    session = await _session(member_user, in_flight=False)
    await SessionRepository.objects.acreate(session=session, position=1, repo_id="group/lib", ref="feature")

    async def fetch():
        with (
            patch("sessions.page_state.ahydrate_thread", _hydration()),
            patch("sessions.repo_state.aget_existing_mr_payload", AsyncMock(return_value=MERGE_REQUEST)),
        ):
            state = await aload_session_state(session, member_user, always_look_up_merge_request=False)
        return turns_payload(state, session)

    before = await fetch()
    await SessionRepository.objects.filter(session=session).aupdate(
        ref="daiv/lib", merge_request_iid=3, merge_request_web_url="https://example.com/lib/mr/3"
    )
    await Run.objects.acreate(
        session=session,
        trigger_type=SessionOrigin.UI_JOB,
        repo_id=session.repo_id,
        status=RunStatus.SUCCESSFUL,
        publish_errors=[{"repo_id": "group/lib", "error": "push rejected"}],
    )
    after = await fetch()

    unchanged = {"mr_draft": False, "diff_stats": None, "can_act": True, "submodule": None}
    main = {
        "repo_id": "group/project",
        "ref": "daiv/fix",
        "mr_url": "https://example.com/mr/5",
        "mr_iid": 5,
        "mr_title": "Fix",
        **unchanged,
        "errors": [],
    }
    lib = {"repo_id": "group/lib", "ref": "feature", "mr_url": "", "mr_iid": None, "mr_title": "", **unchanged}
    published = {
        **lib,
        "ref": "daiv/lib",
        "mr_url": "https://example.com/lib/mr/3",
        "mr_iid": 3,
        "errors": ["push rejected"],
    }
    assert before["repositories"] == {"rows": [main, {**lib, "errors": []}], "ran": True}
    assert after["repositories"] == {"rows": [main, published], "ran": True}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("runnable", "can_act"), [({"group/project", "group/core"}, True), ({"group/project"}, False)])
async def test_each_submodule_with_a_merge_request_gets_a_card_naming_its_path_and_parent(
    member_user, runnable, can_act
):
    session = await _session(member_user, in_flight=False)
    await SessionSubmodule.objects.acreate(
        session=session,
        root_repo_id="group/project",
        parent_repo_id="group/project",
        path="libs/core",
        repo_id="group/core",
        ref="daiv/core",
        merge_request_iid=12,
        merge_request_web_url="https://example.com/core/mr/12",
        merge_request_title="Core fix",
    )
    await SessionSubmodule.objects.acreate(
        session=session, root_repo_id="group/project", parent_repo_id="group/core", path="libs/core/fmt",
        repo_id="group/fmt",
    )  # fmt: skip

    with (
        patch("sessions.page_state.ahydrate_thread", _hydration()),
        patch("sessions.page_state.aget_cached_mr_payload", AsyncMock(return_value=(None, True))),
        patch("sessions.page_state.runnable_repo_ids", Mock(return_value=runnable)),
    ):
        state = await aload_session_state(session, member_user, always_look_up_merge_request=False)

    main, submodule = state.header["repositories"]["rows"]
    assert main["submodule"] is None
    assert submodule == {
        "repo_id": "group/core",
        "ref": "daiv/core",
        "mr_url": "https://example.com/core/mr/12",
        "mr_iid": 12,
        "mr_title": "Core fix",
        "mr_draft": False,
        "diff_stats": None,
        "can_act": can_act,
        "submodule": {"path": "libs/core", "parent": "group/project"},
        "errors": [],
    }


@pytest.mark.django_db(transaction=True)
async def test_a_fetch_shows_references_added_after_the_session_was_loaded(member_user):
    session = await _session(member_user, in_flight=False)
    await Session.objects.filter(pk=session.pk).aupdate(external_refs=[{"key": "PROJ-12", "provider": "jira"}])

    with patch("sessions.page_state.ahydrate_thread", _hydration()):
        state = await aload_session_state(session, member_user, always_look_up_merge_request=False)

    assert [card["key"] for card in turns_payload(state, session)["references"]] == ["PROJ-12"]


def _catalog(slug: str) -> None:
    RepositoryCatalog.objects.create(
        provider="gitlab",
        slug=slug,
        name=slug.split("/")[-1],
        default_branch="main",
        html_url=f"https://example/{slug}",
        synced_at=timezone.now(),
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("listed", [False, True])
async def test_a_service_account_acts_only_on_a_repository_its_list_names(service_account, listed):
    session = await _session(service_account, in_flight=False)
    await sync_to_async(_catalog)(session.repo_id)
    if listed:
        await sync_to_async(ServiceAccountRepository.objects.add)(service_account, session.repo_id)

    with (
        patch("sessions.page_state.ahydrate_thread", _hydration()),
        patch("sessions.page_state.aget_cached_mr_payload", AsyncMock(return_value=(None, True))),
        patch("sessions.page_state.runnable_repo_ids", new=runnable_repo_ids),
        patch("codebase.authorization._enqueue_sync"),
    ):
        state = await aload_session_state(session, service_account, always_look_up_merge_request=False)

    assert state.can_act is listed
