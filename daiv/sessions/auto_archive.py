from __future__ import annotations

import logging

from django.db import transaction
from django.utils import timezone

from asgiref.sync import sync_to_async

from sessions.live.notify import session_changed
from sessions.models import ArchivedMerge, MergeRequestOwnership, Session, SessionRepository

logger = logging.getLogger("daiv.sessions")


class MergeArchive:
    """Archives every session that worked on a merged merge request (:meth:`SessionQuerySet.on_merge_request`), unless
    it still has live work (:meth:`SessionQuerySet.without_live_work`).

    One that owns another open merge request is archived when that one merges. One held back only by its own unfinished
    run, waking inbox event or unsettled submodule merge (``sessions.submodule_merges``), or by a leg's unfinished run
    or open merge request, is marked ``archive_pending``, and archived by :meth:`settle` once that work ends: when a run
    of its own or of one of its legs ends, when its submodule merge is settled, or when a leg's merge request merges or
    closes. Each merge is handled once (``ArchivedMerge``), so a redelivered merge archives nothing, not even a session
    someone has unarchived since.

    A session it archives is marked ``archived_by_merge``, which lets a job continue it (:meth:`reopen`); one a person
    archived refuses the job. One it leaves listed moves off the merged branch at once, an archived one when it is
    unarchived.
    """

    def __init__(self, repo_id: str, merge_request_iid: int) -> None:
        self.repo_id = repo_id
        self.merge_request_iid = merge_request_iid

    async def aarchive(self) -> list[str]:
        """Archive the merge request's sessions; returns their thread ids."""
        archived = await sync_to_async(self._archive)()
        if archived:
            logger.info(
                "Archived the sessions of merged %s!%s: %s", self.repo_id, self.merge_request_iid, ", ".join(archived)
            )
        return archived

    @transaction.atomic
    def _archive(self) -> list[str]:
        on_it = Session.objects.on_merge_request(self.merge_request_iid, repo_id=self.repo_id)
        archived_ats = dict(on_it.values_list("pk", "archived_at"))
        if not archived_ats:
            return []
        _, created = ArchivedMerge.objects.get_or_create(repo_id=self.repo_id, merge_request_iid=self.merge_request_iid)
        if not created:
            return []
        candidates = [pk for pk, archived_at in archived_ats.items() if archived_at is None]
        archived = self._archive_idle(candidates)
        Session.objects.filter(pk__in=candidates, archived_at__isnull=True).without_open_merge_request().update(
            archive_pending=True
        )
        still_listed = Session.objects.select_for_update().filter(pk__in=candidates, archived_at__isnull=True)
        for session in still_listed.order_by("pk"):
            if self._leave_merged_branches(session):
                session_changed(session.pk)
        return archived

    @classmethod
    def settle(cls, thread_id: str) -> list[str]:
        """Archive ``thread_id`` and the coordinator that delegated it, each if a merge left it pending and none of its
        work is live any more; returns the thread ids it archived."""
        fields = ("archive_pending", "parent_id", "parent__archive_pending")
        row = Session.objects.filter(pk=thread_id).values_list(*fields)
        if (found := row.first()) is None:
            return []
        pending, parent_id, parent_pending = found
        return cls._archive_idle([pk for pk, due in ((thread_id, pending), (parent_id, parent_pending)) if due])

    @classmethod
    def reopen(cls, session: Session) -> None:
        """Unarchive ``session`` for a job that continues it, when a merge archived it. SYNC ONLY, with the session row
        locked."""
        if session.archived_by_merge:
            cls._unarchive(session)
            session_changed(session.pk, needs_you=True)

    @classmethod
    @transaction.atomic
    def unarchive(cls, thread_id: str) -> bool:
        """Unarchive ``thread_id`` for a person, whoever archived it; returns whether it was archived. SYNC ONLY."""
        session = Session.objects.select_for_update().get(pk=thread_id)
        if session.archived_at is None:
            return False
        cls._unarchive(session)
        return True

    @staticmethod
    def _unarchive(session: Session) -> None:
        session.archived_at, session.archived_by_merge = None, False
        session.save(update_fields=["archived_at", "archived_by_merge"])
        MergeArchive._leave_merged_branches(session)

    @staticmethod
    def _leave_merged_branches(session: Session) -> bool:
        """Move each repository of the locked ``session`` that is on a merged branch to its default one, so new changes
        open a merge request instead of reaching the merged one; returns whether any was."""
        merged = [
            repository
            for repository in (session, *SessionRepository.objects.filter(session=session))
            if repository.ref
            and MergeRequestOwnership.objects.is_merged_branch(
                repository.repo_id, repository.ref, merge_request_iid=repository.merge_request_iid
            )
        ]
        for repository in merged:
            repository.ref = ""
            repository.save(update_fields=["ref"])
        return bool(merged)

    @staticmethod
    def _archive_idle(thread_ids: list[str]) -> list[str]:
        """Archive each of ``thread_ids`` that is unarchived and has no live work, and poke its page and Needs you;
        returns the thread ids it archived.

        The live-work check is part of the ``UPDATE``, so work that starts after the caller read ``thread_ids`` keeps
        its session.
        """
        if not thread_ids:
            return []
        now = timezone.now()
        updated = (
            Session.objects
            .filter(pk__in=thread_ids, archived_at__isnull=True)
            .without_live_work()
            .update(archived_at=now, archive_pending=False, archived_by_merge=True)
        )
        if updated == len(thread_ids):
            archived = list(thread_ids)
        else:
            archived = list(Session.objects.filter(pk__in=thread_ids, archived_at=now).values_list("pk", flat=True))
        for thread_id in archived:
            session_changed(thread_id, needs_you=True)
        return archived
