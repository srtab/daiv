import uuid
from unittest.mock import AsyncMock, patch

from django.utils import timezone

import pytest
from asgiref.sync import sync_to_async
from sessions.auto_archive import MergeArchive
from sessions.inbox.ownership import Ownerships
from sessions.inbox.post import Inbox
from sessions.models import (
    EventKind,
    InboxEvent,
    MergeRequestOwnership,
    MergeRequestState,
    Run,
    RunStatus,
    Session,
    SessionOrigin,
)

from accounts.models import User
from tests.unit_tests.sessions.conftest import amake_owned_merge_request

pytestmark = pytest.mark.django_db(transaction=True)

REPO = "group/repo"
MR = {"merge_request_id": 9, "source_branch": "chore/install-gettext", "title": "Install gettext"}


async def _user(username: str) -> User:
    return await User.objects.acreate(username=username, email=f"{username}@example.com")


async def _publishing_run(user: User | None, trigger: str = SessionOrigin.CHAT, title: str = "") -> Run:
    session = await Session.objects.acreate(
        thread_id=str(uuid.uuid4()),
        origin=SessionOrigin.CHAT,
        repo_id=REPO,
        ref=MR["source_branch"],
        user=user,
        title=title,
    )
    return await Run.objects.acreate(
        session=session, trigger_type=trigger, repo_id=REPO, status=RunStatus.RUNNING, user=user
    )


async def _claim(run: Run, sha: str = "e96f1f77") -> MergeRequestOwnership:
    return await Ownerships.aclaim(run_id=run.pk, merge_request=MR, pushed_sha=sha)


async def _events(session_id: str) -> list[InboxEvent]:
    return [event async for event in InboxEvent.objects.filter(session_id=session_id).order_by("created_at", "id")]


async def _replaced_owner_session() -> MergeRequestOwnership:
    """The ownership of !9 after alice's owning session was deleted and a replacement made for her."""
    alice = await _user("alice")
    run = await _publishing_run(alice)
    await _claim(run)
    await Session.objects.filter(pk=run.session_id).adelete()
    return await Ownerships(REPO).afind_open(9, title="Install gettext")


REPLACED_NOTICE = (
    "The session that owned !9 was deleted, so this one was made for it; CI results and mentions on !9 come here "
    "from now on."
)


class TestClaimRules:
    async def test_the_first_publish_creates_the_ownership(self):
        alice = await _user("alice")
        run = await _publishing_run(alice)

        ownership = await _claim(run)

        assert (ownership.repo_id, ownership.merge_request_iid) == (REPO, 9)
        assert (ownership.session_id, ownership.owner_id) == (run.session_id, alice.pk)
        assert ownership.source_branch == "chore/install-gettext"
        assert ownership.last_daiv_sha == "e96f1f77"

    async def test_the_first_claim_records_the_draft_flag_and_later_ones_leave_it_to_the_webhooks(self):
        run = await _publishing_run(await _user("alice"))

        assert (await Ownerships.aclaim(run_id=run.pk, merge_request={**MR, "draft": True}, pushed_sha="a1")).draft
        assert (await _claim(run, sha="b2")).draft
        await Ownerships(REPO).aset_draft(9, draft=False)
        await Ownerships.aclaim(run_id=run.pk, merge_request={**MR, "draft": True}, pushed_sha="c3")
        assert not (await MergeRequestOwnership.objects.aget()).draft

    async def test_a_publish_from_another_session_of_the_same_person_moves_it(self):
        alice = await _user("alice")
        first, second = await _publishing_run(alice), await _publishing_run(alice)
        await _claim(first)

        ownership = await _claim(second, sha="0a1b2c3d")

        assert ownership.session_id == second.session_id
        assert ownership.last_daiv_sha == "0a1b2c3d"
        assert await _events(first.session_id) == []

    async def test_two_ownerless_sessions_count_as_the_same_person(self):
        first, second = await _publishing_run(None), await _publishing_run(None)
        await _claim(first)

        assert (await _claim(second)).session_id == second.session_id

    async def test_a_session_with_a_user_takes_it_from_an_ownerless_one_and_tells_it(self):
        alice = await _user("alice")
        ownerless, owned = await _publishing_run(None), await _publishing_run(alice)
        await _claim(ownerless)

        ownership = await _claim(owned)

        assert (ownership.session_id, ownership.owner_id) == (owned.session_id, alice.pk)
        [notice] = await _events(ownerless.session_id)
        assert (notice.kind, notice.wake) == (EventKind.NOTICE, False)
        assert "a session of alice" in notice.payload["text"]

    async def test_another_persons_publish_leaves_it_and_tells_the_owner(self):
        alice, bob = await _user("alice"), await _user("bob")
        owner, other = await _publishing_run(alice), await _publishing_run(bob, title="Bump gettext")
        await _claim(owner)

        ownership = await _claim(other, sha="0a1b2c3d")

        assert (ownership.session_id, ownership.owner_id) == (owner.session_id, alice.pk)
        assert ownership.last_daiv_sha == "0a1b2c3d"
        [event] = await _events(owner.session_id)
        assert (event.kind, event.wake, event.ref) == (EventKind.FOREIGN_PUBLISH, False, "chore/install-gettext")
        web_url = event.payload.pop("web_url")
        assert event.payload == {
            "thread_id": other.session_id,
            "owner_username": "bob",
            "sha": "0a1b2c3d",
            "title": "Bump gettext",
        }
        assert web_url.startswith("https://")
        assert web_url.endswith(f"/sessions/{other.session_id}/")
        assert await _events(other.session_id) == []

    async def test_both_notices_name_a_service_account_by_its_name(self, service_account):
        ownerless, rts = await _publishing_run(None), await _publishing_run(service_account)
        bobs = await _publishing_run(await _user("bob"))
        await _claim(ownerless)
        await _claim(rts)
        [taken] = await _events(ownerless.session_id)
        assert "a session of RT" in taken.payload["text"]
        await MergeRequestOwnership.objects.aupdate(session_id=bobs.session_id, owner_id=bobs.user_id)

        await _claim(rts, sha="0a1b2c3d")

        [published] = await _events(bobs.session_id)
        assert published.payload["owner_username"] == "RT"

    async def test_a_deleted_owners_session_counts_as_no_row_for_the_same_person(self):
        alice = await _user("alice")
        gone, current = await _publishing_run(alice), await _publishing_run(alice)
        await _claim(gone)
        await Session.objects.filter(pk=gone.session_id).adelete()

        assert (await _claim(current)).session_id == current.session_id

    async def test_a_deleted_owners_session_still_keeps_it_from_another_person_and_its_replacement_is_told(self):
        alice, bob = await _user("alice"), await _user("bob")
        gone, other = await _publishing_run(alice), await _publishing_run(bob)
        await _claim(gone)
        await Session.objects.filter(pk=gone.session_id).adelete()

        ownership = await _claim(other, sha="0a1b2c3d")

        replacement = await Session.objects.aget(pk=ownership.session_id)
        assert ownership.owner_id == alice.pk
        assert (replacement.user_id, replacement.title) == (alice.pk, "Install gettext")
        notice, published = await _events(replacement.pk)
        assert (notice.kind, notice.payload["text"]) == (EventKind.NOTICE, REPLACED_NOTICE)
        assert (published.kind, published.payload["sha"]) == (EventKind.FOREIGN_PUBLISH, "0a1b2c3d")
        assert await _events(other.session_id) == []

    async def test_an_unknown_merge_request_claims_nothing(self):
        run = await _publishing_run(None)

        assert await Ownerships.aclaim(run_id=run.pk, merge_request=None, pushed_sha="e96f1f77") is None
        assert not await MergeRequestOwnership.objects.aexists()


class TestAttempts:
    @pytest.mark.parametrize(
        "trigger",
        [
            SessionOrigin.CHAT, SessionOrigin.MR_WEBHOOK, SessionOrigin.API_JOB, SessionOrigin.MCP_JOB,
            SessionOrigin.UI_JOB, SessionOrigin.ISSUE_WEBHOOK, SessionOrigin.SCHEDULE,
        ],
    )  # fmt: skip
    async def test_a_publish_a_person_started_gives_the_attempts_back(self, trigger):
        alice = await _user("alice")
        await _claim(await _publishing_run(alice))
        await MergeRequestOwnership.objects.aupdate(attempts=3)

        assert (await _claim(await _publishing_run(alice, trigger))).attempts == 0

    @pytest.mark.parametrize(
        "trigger", [SessionOrigin.PIPELINE_WEBHOOK, SessionOrigin.DELEGATION_RESUME, SessionOrigin.DELEGATED_JOB]
    )
    async def test_a_publish_daiv_started_keeps_the_attempts_spent(self, trigger):
        alice = await _user("alice")
        await _claim(await _publishing_run(alice))
        await MergeRequestOwnership.objects.aupdate(attempts=2)

        assert (await _claim(await _publishing_run(alice, trigger))).attempts == 2


class TestJudgedPipeline:
    async def test_a_new_commit_forgets_the_pipeline_judged_against_the_previous_one(self):
        """A pipeline on the new commit judged before the claim was taken for someone else's; it is judged again."""
        alice = await _user("alice")
        run = await _publishing_run(alice)
        await _claim(run)
        await MergeRequestOwnership.objects.aupdate(last_pipeline_id=200, last_pipeline_status="failed")

        ownership = await _claim(run, sha="0a1b2c3d")

        assert (ownership.last_pipeline_id, ownership.last_pipeline_status) == (None, "")

    async def test_the_same_commit_keeps_it(self):
        alice = await _user("alice")
        run = await _publishing_run(alice)
        await _claim(run)
        await MergeRequestOwnership.objects.aupdate(last_pipeline_id=200, last_pipeline_status="failed")

        ownership = await _claim(run)

        assert (ownership.last_pipeline_id, ownership.last_pipeline_status) == (200, "failed")


class TestIsOwned:
    async def test_an_open_merge_request_a_session_owns_is_owned(self):
        await _claim(await _publishing_run(None))

        assert await sync_to_async(Ownerships(REPO).is_owned)(9) is True

    async def test_an_unowned_closed_or_other_repositorys_merge_request_is_not(self):
        await _claim(await _publishing_run(None))
        is_owned = sync_to_async(Ownerships(REPO).is_owned)

        assert await is_owned(10) is False
        assert await sync_to_async(Ownerships("group/other").is_owned)(9) is False
        await MergeRequestOwnership.objects.aupdate(closed_at=timezone.now())
        assert await is_owned(9) is False


class TestOpenOwnership:
    async def test_it_names_the_owning_session(self):
        run = await _publishing_run(None)
        await _claim(run)

        assert (await Ownerships(REPO).afind_open(9)).session.pk == run.session_id

    async def test_an_unowned_or_closed_merge_request_has_none(self):
        await _claim(await _publishing_run(None))
        await MergeRequestOwnership.objects.aupdate(closed_at=timezone.now())

        assert await Ownerships(REPO).afind_open(9) is None
        assert await Ownerships(REPO).afind_open(10) is None

    async def test_a_deleted_owning_session_is_replaced_by_one_for_the_same_person(self):
        alice = await _user("alice")
        run = await _publishing_run(alice)
        await _claim(run)
        await Session.objects.filter(pk=run.session_id).adelete()

        session = (await Ownerships(REPO).afind_open(9, title="Install gettext")).session

        assert session.pk != run.session_id
        assert (session.user_id, session.origin, session.ref) == (
            alice.pk,
            SessionOrigin.PIPELINE_WEBHOOK,
            MR["source_branch"],
        )
        assert session.title == "Install gettext"
        assert (await MergeRequestOwnership.objects.aget()).session_id == session.pk

    async def test_a_replacement_session_is_told_once_why_it_exists(self):
        session = (await _replaced_owner_session()).session

        await Ownerships(REPO).afind_open(9)

        [notice] = await _events(session.pk)
        assert (notice.kind, notice.wake, notice.merge_request_iid) == (EventKind.NOTICE, False, 9)
        assert notice.payload["text"] == REPLACED_NOTICE


class TestMergeRequestState:
    @staticmethod
    async def _close(merged: bool = False) -> bool:
        return await Ownerships(REPO).aclose(9, merged=merged, by_username="sfr", target_branch="main")

    @staticmethod
    async def _owner_session_id() -> str:
        run = await _publishing_run(await _user("alice"))
        await _claim(run)
        return run.session_id

    async def test_a_close_records_whether_it_merged_and_a_reopen_opens_it(self):
        await self._owner_session_id()

        await self._close(merged=True)
        assert (await MergeRequestOwnership.objects.aget()).state == MergeRequestState.MERGED

        await Ownerships(REPO).areopen(9, by_username="sfr")
        assert (await MergeRequestOwnership.objects.aget()).state == MergeRequestState.OPEN

        await self._close(merged=False)
        assert (await MergeRequestOwnership.objects.aget()).state == MergeRequestState.CLOSED

    @pytest.mark.parametrize(
        ("closed", "merged", "state"),
        [
            (False, False, MergeRequestState.DRAFT),
            (True, True, MergeRequestState.MERGED),
            (True, False, MergeRequestState.CLOSED),
        ],
    )
    async def test_an_open_draft_is_draft_until_merged_or_closed(self, closed, merged, state):
        await amake_owned_merge_request(
            repo_id=REPO, merge_request_iid=9, draft=True, merged=merged, closed_at=timezone.now() if closed else None
        )

        assert (await MergeRequestOwnership.objects.aget()).state == state
        assert await sync_to_async(MergeRequestOwnership.states_of)([(REPO, 9)]) == {(REPO, 9): state}

    async def test_a_reopen_records_whether_it_is_a_draft(self):
        await amake_owned_merge_request(repo_id=REPO, merge_request_iid=9, closed_at=timezone.now())

        assert await Ownerships(REPO).areopen(9, by_username="sfr", draft=True)
        assert (await MergeRequestOwnership.objects.aget()).state == MergeRequestState.DRAFT

    async def test_a_draft_toggle_changes_only_an_open_owned_merge_request(self):
        await amake_owned_merge_request(repo_id=REPO, merge_request_iid=9)
        await amake_owned_merge_request(
            thread_id="closed", repo_id=REPO, merge_request_iid=10, closed_at=timezone.now()
        )
        ownerships = Ownerships(REPO)

        assert await ownerships.aset_draft(9, draft=True) is True
        assert await ownerships.aset_draft(9, draft=True) is False
        assert await ownerships.aset_draft(10, draft=True) is False
        assert await ownerships.aset_draft(11, draft=True) is False
        drafts = {row.merge_request_iid: row.draft async for row in MergeRequestOwnership.objects.all()}
        assert drafts == {9: True, 10: False}

    async def test_a_close_after_a_reopen_is_remembered_again(self):
        session_id = await self._owner_session_id()

        await self._close()
        await Ownerships(REPO).areopen(9, by_username="sfr")
        await self._close()

        assert [event.kind for event in await _events(session_id)] == [
            EventKind.MR_CLOSED,
            EventKind.NOTICE,
            EventKind.MR_CLOSED,
        ]

    async def test_a_redelivered_close_posts_nothing(self):
        session_id = await self._owner_session_id()
        assert await self._close()

        assert not await self._close()

        assert len(await _events(session_id)) == 1

    async def test_a_close_another_delivery_recorded_meanwhile_posts_nothing(self):
        session_id = await self._owner_session_id()
        owned = await Ownerships(REPO).afind_open(9)
        await MergeRequestOwnership.objects.aupdate(closed_at=timezone.now())

        with patch.object(Ownerships, "afind_open", new=AsyncMock(return_value=owned)):
            assert not await self._close()

        assert await _events(session_id) == []

    @staticmethod
    def _failing_post(meanwhile=None):
        async def post(*args, **kwargs):
            if meanwhile is not None:
                await MergeRequestOwnership.objects.aupdate(closed_at=meanwhile)
            raise RuntimeError("db down")

        return patch.object(Inbox, "apost", new=AsyncMock(side_effect=post))

    async def test_a_close_whose_event_could_not_be_posted_is_posted_on_redelivery(self):
        session_id = await self._owner_session_id()

        with self._failing_post(), pytest.raises(RuntimeError):
            await self._close()

        assert await self._close()
        assert [event.kind for event in await _events(session_id)] == [EventKind.MR_CLOSED]

    async def test_a_failed_close_leaves_a_close_recorded_meanwhile(self):
        await self._owner_session_id()
        later = timezone.now()

        with self._failing_post(meanwhile=later), pytest.raises(RuntimeError):
            await self._close()

        assert (await MergeRequestOwnership.objects.aget()).closed_at == later

    async def test_a_reopen_whose_notice_could_not_be_posted_is_posted_on_redelivery(self):
        session_id = await self._owner_session_id()
        await self._close()

        with self._failing_post(), pytest.raises(RuntimeError):
            await Ownerships(REPO).areopen(9, by_username="sfr")

        assert await Ownerships(REPO).areopen(9, by_username="sfr")
        assert [event.kind for event in await _events(session_id)] == [EventKind.MR_CLOSED, EventKind.NOTICE]

    async def test_a_failed_reopen_leaves_a_close_recorded_meanwhile(self):
        await self._owner_session_id()
        await self._close()
        later = timezone.now()

        with self._failing_post(meanwhile=later), pytest.raises(RuntimeError):
            await Ownerships(REPO).areopen(9, by_username="sfr")

        assert (await MergeRequestOwnership.objects.aget()).closed_at == later


class TestOwnershipForBranch:
    async def test_it_finds_the_open_ownership_of_a_branch(self):
        await _claim(await _publishing_run(None))

        assert (await Ownerships(REPO).afor_branch(MR["source_branch"])).merge_request_iid == 9
        assert await Ownerships(REPO).afor_branch("other") is None

    async def test_a_closed_one_is_not_found(self):
        await _claim(await _publishing_run(None))
        await MergeRequestOwnership.objects.aupdate(closed_at=timezone.now())

        assert await Ownerships(REPO).afor_branch(MR["source_branch"]) is None


class TestSiblingRepository:
    """A multi-repository run claims the merge request it published in another repository for its session."""

    SIBLING = "group/lib"

    async def _claim_sibling(self, run: Run, sha: str = "5f6e7d8c") -> MergeRequestOwnership:
        return await Ownerships.aclaim(run_id=run.pk, merge_request=MR, pushed_sha=sha, repo_id=self.SIBLING)

    async def test_it_is_owned_by_the_runs_session_apart_from_the_main_repositorys_merge_request_of_the_same_iid(self):
        run = await _publishing_run(await _user("alice"))

        main = await _claim(run)
        sibling = await self._claim_sibling(run)

        assert (sibling.repo_id, sibling.merge_request_iid, sibling.session_id) == (self.SIBLING, 9, run.session_id)
        assert (sibling.last_daiv_sha, main.last_daiv_sha) == ("5f6e7d8c", "e96f1f77")
        assert await MergeRequestOwnership.objects.acount() == 2

    async def test_moving_both_merge_requests_tells_the_previous_session_of_each(self):
        alice = await _user("alice")
        first, second = await _publishing_run(None), await _publishing_run(alice)
        await _claim(first)
        await self._claim_sibling(first)

        await _claim(second)
        await self._claim_sibling(second)

        notices = await _events(first.session_id)
        assert [(event.repo_id, event.payload["text"].split()[0]) for event in notices] == [
            ("", "!9"),
            (self.SIBLING, f"{self.SIBLING}!9"),
        ]

    async def test_its_close_and_reopen_reach_the_session_naming_the_repository(self):
        run = await _publishing_run(await _user("alice"))
        await self._claim_sibling(run)

        await Ownerships(self.SIBLING).aclose(9, merged=False, by_username="sfr", target_branch="main")
        await Ownerships(self.SIBLING).areopen(9, by_username="sfr")

        closed, reopened = await _events(run.session_id)
        assert (closed.kind, closed.repo_id, closed.merge_request_iid) == (EventKind.MR_CLOSED, self.SIBLING, 9)
        assert reopened.repo_id == self.SIBLING
        assert reopened.payload["text"].startswith(f"{self.SIBLING}!9 was reopened")

    async def test_a_push_daiv_did_not_make_is_remembered_on_the_repositorys_branch(self):
        run = await _publishing_run(await _user("alice"))
        await self._claim_sibling(run)

        await Ownerships(self.SIBLING).aclassify_push(
            branch=MR["source_branch"], before="5f6e7d8c", after="0a1b2c3d", pusher_username="bob", commit_count=1
        )

        [pushed] = await _events(run.session_id)
        assert (pushed.kind, pushed.repo_id, pushed.ref) == (EventKind.BRANCH_PUSHED, self.SIBLING, MR["source_branch"])

    async def test_a_push_a_run_of_the_session_recorded_as_its_own_is_not_remembered(self):
        """The claim lags the push; the run already recorded the commit as DAIV's."""
        run = await _publishing_run(await _user("alice"))
        await self._claim_sibling(run)
        await Run.objects.filter(pk=run.pk).aupdate(sibling_pushed_shas=["0a1b2c3d"])

        await Ownerships(self.SIBLING).aclassify_push(
            branch=MR["source_branch"], before="5f6e7d8c", after="0a1b2c3d", pusher_username="daiv", commit_count=1
        )

        assert await _events(run.session_id) == []

    async def test_a_late_push_an_earlier_run_of_the_session_recorded_as_its_own_is_not_remembered(self):
        """A later run moved ``last_daiv_sha`` on before the earlier run's push reached DAIV."""
        run = await _publishing_run(await _user("alice"))
        await self._claim_sibling(run, sha="0a1b2c3d")
        await Run.objects.filter(pk=run.pk).aupdate(sibling_pushed_shas=["0a1b2c3d"])
        later = await Run.objects.acreate(
            session_id=run.session_id, trigger_type=SessionOrigin.CHAT, repo_id=REPO, status=RunStatus.RUNNING
        )
        await self._claim_sibling(later, sha="9f8e7d6c")
        await Run.objects.filter(pk=later.pk).aupdate(sibling_pushed_shas=["9f8e7d6c"])

        await Ownerships(self.SIBLING).aclassify_push(
            branch=MR["source_branch"], before="5f6e7d8c", after="0a1b2c3d", pusher_username="daiv", commit_count=1
        )

        assert await _events(run.session_id) == []


class TestCloseSettlesAMergeArchive:
    @pytest.mark.parametrize("merged", [True, False])
    async def test_closing_a_legs_merge_request_archives_the_coordinator_a_merge_left_pending(self, merged):
        await amake_owned_merge_request(thread_id="coord", closed_at=timezone.now(), merged=True)
        leg = await Session.objects.acreate(
            thread_id="leg", origin=SessionOrigin.DELEGATED_JOB, repo_id=REPO, parent_id="coord"
        )
        await MergeRequestOwnership.objects.acreate(repo_id=REPO, merge_request_iid=8, session=leg, source_branch="leg")
        assert await MergeArchive(REPO, 7).aarchive() == []

        await Ownerships(REPO).aclose(8, merged=merged, by_username="u", target_branch="main")

        assert (await Session.objects.aget(pk="coord")).archived_at is not None
        assert (await Session.objects.aget(pk="leg")).archived_at is None
