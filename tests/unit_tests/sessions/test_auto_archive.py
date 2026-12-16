from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import timezone

import pytest
from asgiref.sync import sync_to_async
from sessions.auto_archive import MergeArchive
from sessions.models import (
    ArchivedMerge,
    EventKind,
    InboxEvent,
    MergeRequestOwnership,
    Run,
    RunStatus,
    Session,
    SessionOrigin,
    SessionRepository,
    SessionSubmodule,
)

from tests.unit_tests.sessions.conftest import amake_owned_merge_request


async def _merged(thread_id: str, iid: int = 7) -> MergeRequestOwnership:
    return await amake_owned_merge_request(
        thread_id=thread_id, merge_request_iid=iid, closed_at=timezone.now(), merged=True
    )


async def _leg(thread_id: str, parent_id: str) -> Session:
    return await Session.objects.acreate(
        thread_id=thread_id, origin=SessionOrigin.DELEGATED_JOB, repo_id="group/repo", parent_id=parent_id
    )


@pytest.mark.django_db(transaction=True)
class TestMergeArchive:
    async def test_every_session_on_the_merge_request_is_archived(self):
        owner = await _merged("owner")
        await Session.objects.acreate(
            thread_id="review", origin=SessionOrigin.MR_WEBHOOK, repo_id="group/repo", merge_request_iid=7
        )
        issue = await Session.objects.acreate(
            thread_id="issue", origin=SessionOrigin.ISSUE_WEBHOOK, repo_id="group/repo"
        )
        await Run.objects.acreate(
            session=issue,
            trigger_type=SessionOrigin.ISSUE_WEBHOOK,
            repo_id="group/repo",
            merge_request_iid=7,
            status=RunStatus.SUCCESSFUL,
        )

        archived = await MergeArchive("group/repo", 7).aarchive()

        assert set(archived) == {owner.session_id, "review", "issue"}
        assert not await Session.objects.filter(archived_at__isnull=True).aexists()
        assert not await Session.objects.filter(archived_by_merge=False).aexists()

    async def test_another_repository_or_merge_request_is_left_alone(self):
        other_repo = await Session.objects.acreate(thread_id="other-repo", origin=SessionOrigin.CHAT, repo_id="o/r")
        await Run.objects.acreate(
            session=other_repo, trigger_type=SessionOrigin.CHAT, repo_id="o/r", merge_request_iid=7
        )
        await Session.objects.acreate(
            thread_id="other-mr", origin=SessionOrigin.MR_WEBHOOK, repo_id="group/repo", merge_request_iid=8
        )

        assert await MergeArchive("group/repo", 7).aarchive() == []
        assert not await Session.objects.filter(archived_at__isnull=False).aexists()

    async def test_a_session_that_published_on_an_extra_repository_is_archived(self):
        shared = await Session.objects.acreate(thread_id="shared", origin=SessionOrigin.CHAT, repo_id="group/main")
        await SessionRepository.objects.acreate(session=shared, position=1, repo_id="group/repo", merge_request_iid=7)

        assert await MergeArchive("group/repo", 7).aarchive() == ["shared"]

    async def test_a_leg_merging_before_its_coordinator_is_followed_by_the_coordinator(self):
        coordinator = await amake_owned_merge_request(thread_id="coord", merge_request_iid=7)
        leg = await _leg("leg", "coord")
        await MergeRequestOwnership.objects.acreate(
            repo_id="group/repo",
            merge_request_iid=8,
            session=leg,
            source_branch="leg",
            closed_at=timezone.now(),
            merged=True,
        )

        assert await MergeArchive("group/repo", 8).aarchive() == ["leg"]

        await MergeRequestOwnership.objects.filter(pk=coordinator.pk).aupdate(closed_at=timezone.now(), merged=True)
        assert await MergeArchive("group/repo", 7).aarchive() == ["coord"]

    async def test_a_session_owning_another_open_merge_request_is_left_alone(self):
        merged = await _merged("s")
        await MergeRequestOwnership.objects.acreate(
            repo_id="group/repo", merge_request_iid=8, session_id=merged.session_id, source_branch="other"
        )

        assert await MergeArchive("group/repo", 7).aarchive() == []

    async def test_a_coordinator_with_an_unfinished_leg_run_waits(self):
        await _merged("coord")
        leg = await _leg("leg", "coord")
        await Run.objects.acreate(
            session=leg, trigger_type=SessionOrigin.DELEGATED_JOB, repo_id="group/repo", status=RunStatus.RUNNING
        )

        assert await MergeArchive("group/repo", 7).aarchive() == []

    async def test_a_coordinator_follows_a_leg_whose_run_ended_without_a_merge_request(self):
        await _merged("coord")
        leg = await _leg("leg", "coord")
        await Run.objects.acreate(
            session=leg, trigger_type=SessionOrigin.DELEGATED_JOB, repo_id="group/repo", status=RunStatus.RUNNING
        )
        assert await MergeArchive("group/repo", 7).aarchive() == []

        await Run.objects.filter(session=leg).aupdate(status=RunStatus.SUCCESSFUL)

        assert await sync_to_async(MergeArchive.settle)("leg") == ["coord"]
        assert (await Session.objects.aget(pk="coord")).archived_by_merge

    async def test_a_session_owning_another_open_merge_request_waits_for_that_merge_not_a_run(self):
        merged = await _merged("s")
        await MergeRequestOwnership.objects.acreate(
            repo_id="group/repo", merge_request_iid=8, session_id=merged.session_id, source_branch="other"
        )
        await MergeArchive("group/repo", 7).aarchive()

        assert not (await Session.objects.aget(pk="s")).archive_pending

    async def test_a_session_with_an_unfinished_run_is_left_pending(self):
        await _merged("s")
        await Run.objects.acreate(
            session_id="s", trigger_type=SessionOrigin.MR_WEBHOOK, repo_id="group/repo", status=RunStatus.RUNNING
        )

        assert await MergeArchive("group/repo", 7).aarchive() == []
        assert (await Session.objects.aget(pk="s")).archive_pending

    async def test_a_session_with_a_waking_inbox_event_is_left_pending(self):
        await _merged("s")
        await InboxEvent.objects.acreate(session_id="s", kind=EventKind.MENTION, source_key="note:1", wake=True)

        assert await MergeArchive("group/repo", 7).aarchive() == []
        assert (await Session.objects.aget(pk="s")).archive_pending

    async def test_a_session_whose_submodule_merge_is_unsettled_is_left_pending_by_both_merges(self):
        await _merged("s")
        await SessionSubmodule.objects.acreate(
            session_id="s", root_repo_id="group/repo", parent_repo_id="group/repo", path="libs/core",
            repo_id="group/core", merge_request_iid=12, merge_pending=True,
        )  # fmt: skip

        assert await MergeArchive("group/core", 12).aarchive() == []
        assert await MergeArchive("group/repo", 7).aarchive() == []
        assert (await Session.objects.aget(pk="s")).archive_pending

        await SessionSubmodule.objects.filter(session_id="s").aupdate(merge_pending=False, merge_request_iid=None)
        assert await sync_to_async(MergeArchive.settle)("s") == ["s"]

    async def test_a_merge_no_session_worked_on_records_nothing(self):
        assert await MergeArchive("group/repo", 7).aarchive() == []
        assert not await ArchivedMerge.objects.aexists()

    async def test_a_merge_redelivered_after_an_unarchive_spares_a_session_archived_before_it(self):
        await _merged("s")
        await Session.objects.filter(pk="s").aupdate(archived_at=timezone.now())

        assert await MergeArchive("group/repo", 7).aarchive() == []
        await Session.objects.filter(pk="s").aupdate(archived_at=None)
        assert await MergeArchive("group/repo", 7).aarchive() == []

    async def test_a_session_no_merge_left_pending_is_not_settled(self):
        await Session.objects.acreate(thread_id="s", origin=SessionOrigin.CHAT, repo_id="group/repo")

        assert await sync_to_async(MergeArchive.settle)("s") == []

    async def test_a_coordinator_that_owns_no_merged_merge_request_stays(self):
        await Session.objects.acreate(thread_id="coord", origin=SessionOrigin.CHAT, repo_id="group/repo")
        leg = await _leg("leg", "coord")
        await MergeRequestOwnership.objects.acreate(
            repo_id="group/repo",
            merge_request_iid=8,
            session=leg,
            source_branch="leg",
            closed_at=timezone.now(),
            merged=True,
        )

        assert await MergeArchive("group/repo", 8).aarchive() == ["leg"]

    async def test_a_redelivered_merge_archives_nothing_new(self):
        await _merged("s")
        await MergeArchive("group/repo", 7).aarchive()
        first = (await Session.objects.aget(pk="s")).archived_at

        assert await MergeArchive("group/repo", 7).aarchive() == []
        assert (await Session.objects.aget(pk="s")).archived_at == first

    async def test_a_merge_redelivered_after_an_unarchive_archives_nothing(self):
        await _merged("s")
        await MergeArchive("group/repo", 7).aarchive()
        await Session.objects.filter(pk="s").aupdate(archived_at=None)

        assert await MergeArchive("group/repo", 7).aarchive() == []
        assert (await Session.objects.aget(pk="s")).archived_at is None

    async def test_each_archived_session_is_poked(self):
        await _merged("s")

        with patch("sessions.auto_archive.session_changed", new=Mock()) as poke:
            await MergeArchive("group/repo", 7).aarchive()

        poke.assert_called_once_with("s", needs_you=True)


def _archived(*, by_merge: bool = True, **fields) -> Session:
    defaults = {"origin": SessionOrigin.API_JOB, "repo_id": "group/repo", "ref": "daiv/fix"}
    return Session.objects.create(
        thread_id="s", archived_at=timezone.now(), archived_by_merge=by_merge, **(defaults | fields)
    )


def _published(session: Session, iid: int, branch: str, *, repo_id: str = "group/repo", merged: bool = True) -> None:
    MergeRequestOwnership.objects.create(
        repo_id=repo_id,
        merge_request_iid=iid,
        session=session,
        source_branch=branch,
        closed_at=timezone.now(),
        merged=merged,
    )


@pytest.mark.django_db
class TestMergeLeavesASessionListed:
    def _listed(self, **fields) -> Session:
        session = Session.objects.create(
            thread_id="s", origin=SessionOrigin.CHAT, repo_id="group/api", ref="daiv/api", **fields
        )
        SessionRepository.objects.create(session=session, position=1, repo_id="group/web", ref="daiv/web")
        return session

    def _refs(self) -> tuple[str, str]:
        session = Session.objects.get(pk="s")
        assert session.archived_at is None
        return session.ref, session.extra_repositories.get().ref

    @pytest.mark.parametrize(
        ("merged", "still_open", "refs"),
        [
            (("group/api", "daiv/api"), ("group/web", "daiv/web"), ("", "daiv/web")),
            (("group/web", "daiv/web"), ("group/api", "daiv/api"), ("daiv/api", "")),
        ],
        ids=["main-merged", "extra-merged"],
    )
    def test_the_repository_that_merged_goes_back_to_its_default_branch(self, merged, still_open, refs):
        session = self._listed()
        _published(session, 7, merged[1], repo_id=merged[0])
        MergeRequestOwnership.objects.create(
            repo_id=still_open[0], merge_request_iid=3, session=session, source_branch=still_open[1]
        )

        with patch("sessions.auto_archive.session_changed", new=Mock()) as poke:
            assert MergeArchive(merged[0], 7)._archive() == []

        assert self._refs() == refs
        poke.assert_called_once_with("s")

    @pytest.mark.parametrize("closed", [False, True], ids=["open", "closed"])
    def test_a_branch_with_a_newer_merge_request_that_did_not_merge_is_kept(self, closed):
        session = self._listed()
        _published(session, 7, "daiv/api", repo_id="group/api")
        MergeRequestOwnership.objects.create(
            repo_id="group/api",
            merge_request_iid=8,
            session=session,
            source_branch="daiv/api",
            closed_at=timezone.now() if closed else None,
        )
        MergeRequestOwnership.objects.create(
            repo_id="group/web", merge_request_iid=3, session=session, source_branch="daiv/web"
        )

        MergeArchive("group/api", 7)._archive()

        assert self._refs() == ("daiv/api", "daiv/web")

    def test_a_session_waiting_for_its_run_to_end_leaves_the_branch_too(self):
        session = self._listed()
        _published(session, 7, "daiv/api", repo_id="group/api")
        Run.objects.create(
            session=session, trigger_type=SessionOrigin.CHAT, repo_id="group/api", status=RunStatus.RUNNING
        )

        MergeArchive("group/api", 7)._archive()

        assert self._refs() == ("", "daiv/web")

    def test_an_archived_session_keeps_the_branch_it_worked_on_until_it_is_unarchived(self):
        session = self._listed()
        _published(session, 7, "daiv/api", repo_id="group/api")

        assert MergeArchive("group/api", 7)._archive() == ["s"]
        assert Session.objects.get(pk="s").ref == "daiv/api"

        MergeArchive.unarchive("s")
        assert self._refs() == ("", "daiv/web")


@pytest.mark.django_db
class TestReopen:
    def _reopen(self, session: Session) -> Session:
        MergeArchive.reopen(session)
        return Session.objects.get(pk=session.pk)

    def test_a_session_a_merge_archived_comes_back_on_its_default_branch(self):
        session = _archived()
        _published(session, 7, "daiv/fix")

        with patch("sessions.auto_archive.session_changed", new=Mock()) as poke:
            reopened = self._reopen(session)

        assert (reopened.archived_at, reopened.archived_by_merge, reopened.ref) == (None, False, "")
        poke.assert_called_once_with("s", needs_you=True)

    def test_a_session_a_person_archived_stays_archived(self):
        session = _archived(by_merge=False)
        _published(session, 7, "daiv/fix")

        reopened = self._reopen(session)

        assert (reopened.archived_at is not None, reopened.ref) == (True, "daiv/fix")

    def test_a_branch_whose_merge_request_was_only_closed_is_kept(self):
        session = _archived()
        _published(session, 7, "daiv/first")
        _published(session, 8, "daiv/fix", merged=False)

        assert self._reopen(session).ref == "daiv/fix"

    def test_a_merged_branch_published_from_again_is_kept(self):
        session = _archived()
        _published(session, 7, "daiv/fix")
        MergeRequestOwnership.objects.create(
            repo_id="group/repo", merge_request_iid=8, session=session, source_branch="daiv/fix"
        )

        assert self._reopen(session).ref == "daiv/fix"

    def test_a_merged_merge_requests_session_keeps_the_branch_it_published_since(self):
        ArchivedMerge.objects.create(repo_id="group/repo", merge_request_iid=7)
        session = _archived(origin=SessionOrigin.MR_WEBHOOK, ref="daiv/since", merge_request_iid=7)
        _published(session, 8, "daiv/since", merged=False)

        assert self._reopen(session).ref == "daiv/since"

    def test_the_session_of_a_merged_merge_request_daiv_only_reviewed_leaves_its_branch(self):
        ArchivedMerge.objects.create(repo_id="group/repo", merge_request_iid=7)
        session = _archived(origin=SessionOrigin.MR_WEBHOOK, ref="feat/theirs", merge_request_iid=7)

        assert self._reopen(session).ref == ""

    def test_only_the_extra_repositories_on_a_merged_branch_leave_it(self):
        session = _archived()
        for position, repo_id in enumerate(("group/merged", "group/unmerged", "group/unpushed"), start=1):
            SessionRepository.objects.create(
                session=session, position=position, repo_id=repo_id, ref="daiv/fix", merge_request_iid=3
            )
        _published(session, 3, "daiv/fix", repo_id="group/merged")
        ArchivedMerge.objects.create(repo_id="group/unpushed", merge_request_iid=3)

        reopened = self._reopen(session)

        refs = dict(session.extra_repositories.values_list("repo_id", "ref"))
        assert (reopened.ref, refs) == (
            "daiv/fix",
            {"group/merged": "", "group/unmerged": "daiv/fix", "group/unpushed": ""},
        )


@pytest.mark.django_db
class TestArchiveRecount:
    def test_auto_archive_recounts_the_owners_needs_you(self, member_user):
        Session.objects.create(thread_id="idle", origin=SessionOrigin.CHAT, repo_id="group/repo", user=member_user)

        with (
            patch("core.ui_events.publisher.session_changed"),
            patch("core.ui_events.publisher.notifications_changed") as recount,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            assert MergeArchive._archive_idle(["idle"]) == ["idle"]

        recount.assert_called_once_with(member_user.pk)

    def test_archiving_nothing_does_not_recount(self):
        with (
            patch("core.ui_events.publisher.notifications_changed") as recount,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            assert MergeArchive._archive_idle(["missing"]) == []

        recount.assert_not_called()
