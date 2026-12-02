"""A code review shown on the commit it reviews: a commit status on GitLab, a check run on GitHub, named
``REVIEW_CHECK_NAME`` (``specs/006-review-commit-status``).

A ``ReviewEntry`` row per review run and commit records what DAIV last sent. A review is accepted where its request,
its merge request and its ``Run`` are all known (:meth:`ReviewEntries.accept`): a job on a merge request a session owns,
a job or mention on one no session owns, and a mention the drain takes for a session's run. One sync
(:meth:`ReviewEntries.sync`, run by ``sync_review_entries_task`` on the interactive queue) derives what the platform
should show from the database and sends it only when it differs from what was last sent: queued while the run waits,
in progress once its checkout is ready (:meth:`ReviewEntries.astart`), then finished with how the run ended. Accepting a
job or an unowned merge request's mention, the start, ``run_ended`` and a five-minute sweep all trigger it, so the
entry converges whatever order they arrive in. Nothing on the run's own path calls the platform.

An entry's commit is the merge request's head when DAIV first sends it. A queued entry whose run starts after the head
moved finishes superseded, and a new row takes the new head. Overlapping reviews of one commit share one platform entry:
in progress while any of them is, never back to queued, and finished with the outcome of the one that ended last. A row
never sent whose run ended before it started, or was deleted, gets no entry (``absent``), as does one first sent after
its run ended unless the head is still the commit it was queued on, a repository with
``pull_request_assistant.review_status`` off when the row is first sent, a GitLab merge request or pipeline that is
gone, and a platform that refuses or rejects DAIV's check. A review that ends waiting for an answer finishes so, and
the run the answer starts reviews again (:meth:`ReviewEntries.resume`).

While any entry of a merge request shows queued or in progress, the merge request carries DAIV's reaction
(``RepoClient.set_review_reaction``) on a platform that ``reacts_while_reviewing``: GitLab's merge request page shows an
entry only as its pipeline's state. An entry that starts or stops showing so is marked ``reaction_owed`` in the same
write, and the reaction is set from the merge request's rows, which clears the mark; one the platform failed to set
stays owed for the sweep.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, ClassVar

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone

from redis.exceptions import LockError
from skills.constants import CODE_REVIEW_SKILL

from automation.agent.agent_settings import resolve_features
from codebase.base import ReviewCheck, ReviewCheckState
from codebase.clients import RepoClient
from codebase.clients.base import PLATFORM_ERRORS, is_not_found, is_transient_platform_error
from codebase.exceptions import ReviewCheckRefused
from codebase.repo_config import RepositoryConfig
from core.site_settings import site_settings
from sessions.inbox.splits import RequestSplits
from sessions.models import ReviewEntry, ReviewEntryState, ReviewOutcome, Run, RunStatus

if TYPE_CHECKING:
    import uuid
    from collections.abc import Iterable

    from django.db.models import QuerySet

logger = logging.getLogger("daiv.sessions")

DESCRIPTION_MAX_LENGTH = 255
ALREADY_REVIEWED = re.compile(r"^\W*already reviewed at\W+[0-9a-f]{7,40}\b", re.IGNORECASE | re.MULTILINE)
STUCK_AFTER = timedelta(minutes=10)
SEND_LOCK_SECONDS = 120
NOT_STARTED = "Review did not start"
SENT = (ReviewEntryState.QUEUED, ReviewEntryState.IN_PROGRESS)

DESCRIPTIONS = {
    ReviewEntryState.QUEUED: "Review queued",
    ReviewEntryState.IN_PROGRESS: "Review in progress",
    ReviewOutcome.COMPLETED: "Review completed",
    ReviewOutcome.ALREADY_REVIEWED: "Already reviewed: no new commits",
    ReviewOutcome.STOPPED: "Review stopped",
    ReviewOutcome.FAILED: "Review failed",
    ReviewOutcome.WAITING_INPUT: "Review waiting for an answer",
    ReviewOutcome.NOT_STARTED: NOT_STARTED,
    ReviewOutcome.SUPERSEDED: "Superseded by a review of a newer commit",
}
CHECK_STATES = {
    ReviewEntryState.QUEUED: ReviewCheckState.QUEUED,
    ReviewEntryState.IN_PROGRESS: ReviewCheckState.IN_PROGRESS,
    ReviewOutcome.COMPLETED: ReviewCheckState.SUCCESS,
    ReviewOutcome.ALREADY_REVIEWED: ReviewCheckState.SUCCESS,
}


def _rejected(err: Exception) -> bool:
    """Whether the platform turned the check down for good: a 4xx other than a conflict or an expired token."""
    code = getattr(err, "response_code", None) or getattr(err, "status", None)
    return isinstance(code, int) and 400 <= code < 500 and code != 409 and not is_transient_platform_error(err)


@dataclass(frozen=True)
class Shown:
    """What one platform entry shows, and the row it shows it for: the row that wants it, or that ended last."""

    state: ReviewEntryState
    outcome: ReviewOutcome | None = None
    row: ReviewEntry | None = None


class ReviewEntries:
    """The review entries of code review runs, and what the git platform shows for them."""

    _refused_repos: ClassVar[set[str]] = set()
    _reaction_refused_repos: ClassVar[set[str]] = set()

    def __init__(self) -> None:
        self._configs: dict[str, RepositoryConfig] = {}
        self._deferred_reactions: set[tuple[str, int]] | None = None

    @staticmethod
    def is_review_request(text: str) -> bool:
        """Whether ``text``, a mention or a job's prompt, is DAIV's ``/code-review`` command."""
        return any(command.command == CODE_REVIEW_SKILL for command in RequestSplits.commands_in(text))

    @classmethod
    def accept(cls, run: Run, repo_id: str, merge_request_iid: int, *, sha: str = "", queue: bool = False) -> None:
        """Record that ``run`` reviews merge request ``merge_request_iid`` of ``repo_id``, inside the caller's
        transaction. With ``queue`` its entry shows queued once that commits, on ``sha`` when the caller knows the merge
        request's head. Reads no configuration and calls no platform. SYNC ONLY."""
        ReviewEntry.objects.create(run=run, repo_id=repo_id, merge_request_iid=merge_request_iid, sha=sha)
        if queue:
            cls.sync_on_commit(run.pk)

    @classmethod
    def carry_over(cls, stopped: QuerySet[Run], run: Run) -> None:
        """Give ``run``, which repeats the ``stopped`` run a worker shutdown ended, that run's review: its unfinished
        entries move to ``run`` unstarted, so the commit never shows the stop; else ``run`` gets a new one. SYNC
        ONLY."""
        unfinished = ReviewEntry.objects.filter(run__in=stopped).exclude(sent_state__in=ReviewEntryState.terminal())
        if unfinished.update(run=run, started_at=None, updated_at=timezone.now()):
            return
        if (entry := ReviewEntry.objects.filter(run__in=stopped).order_by("pk").first()) is not None:
            cls.accept(run, entry.repo_id, entry.merge_request_iid)

    @classmethod
    def resume(cls, run: Run) -> None:
        """Give ``run``, which a person's message starts, the review its session's last run ended asking them about.
        SYNC ONLY."""
        last_ended = (
            Run.objects
            .filter(session_id=run.session_id, finished_at__isnull=False)
            .exclude(pk=run.pk)
            .order_by("-finished_at")
            .values("pk")[:1]
        )
        entry = (
            ReviewEntry.objects
            .filter(run_id=Subquery(last_ended), run__status=RunStatus.WAITING_INPUT, superseded=False)
            .exclude(sent_state=ReviewEntryState.ABSENT)
            .order_by("-pk")
            .first()
        )
        if entry is not None:
            cls.accept(run, entry.repo_id, entry.merge_request_iid)

    @classmethod
    async def astart(cls, run_id: uuid.UUID | str) -> None:
        """The review's checkout is ready (``run_started``): mark ``run_id``'s entries started and enqueue their sync.
        A run with none costs one query. Calls no platform, and never fails the run."""
        try:
            if await ReviewEntry.objects.filter(run_id=run_id, started_at__isnull=True).aupdate(
                started_at=timezone.now()
            ):
                await cls._task().aenqueue(str(run_id))
        except Exception:
            # The run goes on: its entries stay queued until it ends, when ``run_ended`` and the sweep finish them.
            logger.exception("Could not mark the review entries of run_id=%s started", run_id)

    @classmethod
    def sync_on_commit(cls, run_id: uuid.UUID | str) -> None:
        """Enqueue the sync of ``run_id``'s entries once the current transaction commits. SYNC ONLY."""
        transaction.on_commit(partial(cls._enqueue_sync, run_id), robust=True)

    @classmethod
    def _enqueue_sync(cls, run_id: uuid.UUID | str) -> None:
        cls._task().enqueue(str(run_id))

    @staticmethod
    def _task():
        from sessions.tasks import sync_review_entries_task

        return sync_review_entries_task

    def sync(self, run_id: uuid.UUID | str) -> None:
        """Send what the platform should show for ``run_id``'s unfinished entries, when it differs from what was last
        sent. SYNC ONLY."""
        unfinished = ReviewEntry.objects.filter(run_id=run_id).exclude(sent_state__in=ReviewEntryState.terminal())
        for pk in unfinished.order_by("pk").values_list("pk", flat=True):
            self._sync_entry(pk)

    def sweep(self) -> None:
        """Finish the unfinished entries whose run ended or was deleted, which a missed ``run_ended`` left behind, set
        the reactions still owed, and log at ERROR the entries still unfinished ``STUCK_AFTER`` their run ended: the
        run's ``finished_at``, or the row's ``updated_at`` once the run is gone. A row whose platform entry another
        review still running holds open is not stuck. SYNC ONLY."""
        unfinished = ReviewEntry.objects.exclude(sent_state__in=ReviewEntryState.terminal()).filter(
            Q(run__isnull=True) | Q(run__status__in=RunStatus.terminal())
        )
        for pk in unfinished.order_by("pk").values_list("pk", flat=True):
            try:
                self._sync_entry(pk)
            except Exception:
                # One row's failure must not keep the sweep from the others; the next sweep tries it again.
                logger.exception("Could not sync review entry pk=%s", pk)
        owed = ReviewEntry.objects.filter(reaction_owed=True).values_list("repo_id", "merge_request_iid").distinct()
        for repo_id, merge_request_iid in list(owed):
            self._sync_reaction(repo_id, merge_request_iid)
        cutoff = timezone.now() - STUCK_AFTER
        held_open = ReviewEntry.objects.filter(
            repo_id=OuterRef("repo_id"),
            merge_request_iid=OuterRef("merge_request_iid"),
            sha=OuterRef("sha"),
            sent_state__in=SENT,
            run__isnull=False,
        ).exclude(run__status__in=RunStatus.terminal())
        stuck = list(
            unfinished
            .filter(Q(run__finished_at__lt=cutoff) | Q(run__isnull=True, updated_at__lt=cutoff))
            .exclude(Exists(held_open))
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        if stuck:
            logger.error(
                "%d review entries are still unfinished %d minutes after their run ended: pk=%s",
                len(stuck),
                STUCK_AFTER.total_seconds() // 60,
                stuck,
            )

    @property
    def client(self) -> RepoClient:
        return RepoClient.create_instance()

    def _sync_entry(self, pk: int, *, head: str | None = None) -> None:
        entry = ReviewEntry.objects.select_related("run").filter(pk=pk).first()
        if entry is None or entry.sent_state in ReviewEntryState.terminal():
            return
        try:
            if entry.sent_state == ReviewEntryState.UNSENT and not self._ready_to_send(entry, head=head):
                return
            if self._supersede(entry):
                return
        except PLATFORM_ERRORS:
            logger.warning("Could not read what review entry pk=%s needs; a later sync retries it", pk, exc_info=True)
            return
        self._send(entry)

    def _ready_to_send(self, entry: ReviewEntry, *, head: str | None) -> bool:
        """Before ``entry``'s first send: mark it absent when it gets no entry, else fix its commit, the merge
        request's head unless it is queued on the head its caller knew. A review that already ended keeps only the head
        it was queued on: a later head may hold commits it never saw."""
        desired = self._desired(entry, entry.run)
        if (
            desired.state == ReviewEntryState.ABSENT
            or not self._config(entry.repo_id).pull_request_assistant.review_status
        ):
            self._mark_absent([entry.pk])
            return False
        if entry.sha and (desired.state == ReviewEntryState.QUEUED or entry.sha == head):
            return True
        if (head := head or self._head(entry)) is None:
            return False
        if desired.state == ReviewEntryState.FINISHED and head != entry.sha:
            logger.info("Review entry pk=%s ended before it was shown, off the head %s; it gets none", entry.pk, head)
            self._mark_absent([entry.pk])
            return False
        if head != entry.sha:
            try:
                with transaction.atomic():
                    ReviewEntry.objects.filter(pk=entry.pk, sent_state=ReviewEntryState.UNSENT).update(sha=head)
            except IntegrityError:
                logger.warning("Review entry pk=%s repeats its run's entry on %s; it gets none", entry.pk, head)
                self._mark_absent([entry.pk])
                return False
            entry.sha = head
        return True

    def _supersede(self, entry: ReviewEntry) -> bool:
        """When ``entry`` was queued on a commit that is no longer the head its run started on, finish it superseded
        and sync a row on the new head in its place; ``False`` when it isn't."""
        run = entry.run
        if (
            entry.sent_state != ReviewEntryState.QUEUED
            or entry.superseded
            or entry.started_at is None
            or run is None
            or run.status in RunStatus.terminal()
        ):
            return False
        try:
            head = self._head(entry)
        except PLATFORM_ERRORS:
            logger.warning(
                "Could not read the head of %s!%s; its review stays on %s",
                entry.repo_id,
                entry.merge_request_iid,
                entry.sha,
                exc_info=True,
            )
            return False
        if head is None or head == entry.sha:
            return False
        with transaction.atomic():
            ReviewEntry.objects.filter(pk=entry.pk).update(superseded=True, updated_at=timezone.now())
            successor, _ = ReviewEntry.objects.get_or_create(
                run=run,
                sha=head,
                defaults={
                    "repo_id": entry.repo_id,
                    "merge_request_iid": entry.merge_request_iid,
                    "started_at": entry.started_at,
                },
            )
        self._deferred_reactions = deferred = set()
        try:
            self._sync_entry(entry.pk)
            self._sync_entry(successor.pk, head=head)
        finally:
            self._deferred_reactions = None
        for repo_id, merge_request_iid in deferred:
            self._sync_reaction(repo_id, merge_request_iid)
        return True

    def _send(self, entry: ReviewEntry) -> None:
        """Under a lock on ``entry``'s merge request and commit, work out what the rows there show on their shared
        platform entry, and send it when that differs from what was last sent. The lock is the cache's, so no database
        transaction stays open while the platform answers."""
        key = f"review-entry:{entry.repo_id}:{entry.merge_request_iid}:{entry.sha}"
        try:
            with cache.lock(key, timeout=SEND_LOCK_SECONDS, blocking_timeout=SEND_LOCK_SECONDS):  # ty: ignore[missing-attribute]
                toggled = self._send_locked(entry)
        except LockError:
            logger.warning("Could not hold the lock on review entry pk=%s; a later sync retries it", entry.pk)
            return
        if not toggled:
            return
        if self._deferred_reactions is not None:
            self._deferred_reactions.add((entry.repo_id, entry.merge_request_iid))
        else:
            self._sync_reaction(entry.repo_id, entry.merge_request_iid)

    def _send_locked(self, entry: ReviewEntry) -> bool:
        """Returns whether the merge request owes a reaction: its platform entry started or stopped showing queued or
        in progress on a platform that ``reacts_while_reviewing``."""
        rows = list(
            ReviewEntry.objects.filter(
                repo_id=entry.repo_id, merge_request_iid=entry.merge_request_iid, sha=entry.sha
            ).order_by("pk")
        )
        entry = next((row for row in rows if row.pk == entry.pk), entry)
        if entry.sent_state in ReviewEntryState.terminal():
            return False
        group = [row for row in rows if row.pk == entry.pk or row.sent_state in SENT]
        runs = Run.objects.select_related("task_result").in_bulk([row.run_id for row in group if row.run_id])
        desired = {row.pk: self._desired(row, runs.get(row.run_id)) for row in group}
        if desired[entry.pk].state == ReviewEntryState.ABSENT:
            self._mark_absent([entry.pk])
            return False
        sent = next((row for row in group if row.pk != entry.pk), entry)
        shown = self._shown(group, runs, desired)
        if shown.state == ReviewEntryState.QUEUED and sent.sent_state == ReviewEntryState.IN_PROGRESS:
            shown = Shown(ReviewEntryState.IN_PROGRESS)
        platform_id = sent.platform_id
        was_shown = sent.sent_state in SENT
        reacts = self.client.reacts_while_reviewing
        if shown.state != sent.sent_state:
            try:
                platform_id = self.client.set_review_check(
                    entry.repo_id, entry.merge_request_iid, self._check(entry, shown, runs), platform_id=platform_id
                )
            except ReviewCheckRefused as refused:
                self._log_refused(entry.repo_id, refused, seen=self._refused_repos, what="review check")
                platform_id = None
            except PLATFORM_ERRORS as err:
                if not _rejected(err):
                    logger.warning(
                        "Could not set the review check of %s@%s; a later sync retries it",
                        entry.repo_id,
                        entry.sha,
                        exc_info=True,
                    )
                    return False
                logger.warning(
                    "The git platform rejected the review check of %s@%s; it gets none",
                    entry.repo_id,
                    entry.sha,
                    exc_info=True,
                )
                platform_id = None
            else:
                if platform_id is None:
                    logger.info("No pipeline on %s@%s for its review check; it gets none", entry.repo_id, entry.sha)
            if platform_id is None:
                owed = reacts and was_shown
                self._mark_absent([row.pk for row in group], reaction_owed=owed)
                return owed
        sent_fields = (shown.state, shown.outcome or "", platform_id)
        if all((row.sent_state, row.sent_outcome, row.platform_id) == sent_fields for row in group):
            return False
        owed = reacts and was_shown != (shown.state in SENT)
        ReviewEntry.objects.filter(pk__in=[row.pk for row in group]).exclude(
            sent_state__in=ReviewEntryState.terminal()
        ).update(
            sent_state=shown.state,
            sent_outcome=shown.outcome or "",
            platform_id=platform_id,
            updated_at=timezone.now(),
            **({"reaction_owed": True} if owed else {}),
        )
        return owed

    def _sync_reaction(self, repo_id: str, merge_request_iid: int) -> None:
        """Set DAIV's reaction on the merge request from whether any of its entries shows queued or in progress, read
        under a lock on the merge request so the last sync to hold it sends what its rows show now, and clear the
        marks it read. A refusal or a merge request that is gone clears them too; any other failure leaves them for
        the sweep."""
        rows = ReviewEntry.objects.filter(repo_id=repo_id, merge_request_iid=merge_request_iid)
        key = f"review-reaction:{repo_id}:{merge_request_iid}"
        try:
            with cache.lock(key, timeout=SEND_LOCK_SECONDS, blocking_timeout=SEND_LOCK_SECONDS):  # ty: ignore[missing-attribute]
                owed = list(rows.filter(reaction_owed=True).values_list("pk", flat=True))
                reviewing = rows.filter(sent_state__in=SENT).exists()
                try:
                    self.client.set_review_reaction(repo_id, merge_request_iid, reviewing=reviewing)
                except ReviewCheckRefused as refused:
                    self._log_refused(repo_id, refused, seen=self._reaction_refused_repos, what="reaction")
                except PLATFORM_ERRORS as err:
                    if not is_not_found(err):
                        raise
                    logger.info("Merge request %s!%s is gone; it gets no reaction", repo_id, merge_request_iid)
                ReviewEntry.objects.filter(pk__in=owed).update(reaction_owed=False)
        except LockError:
            logger.warning("Could not hold the lock on the review reaction of %s!%s", repo_id, merge_request_iid)
        except PLATFORM_ERRORS:
            logger.warning("Could not set the review reaction on %s!%s", repo_id, merge_request_iid, exc_info=True)

    def _shown(self, group: list[ReviewEntry], runs: dict, desired: dict[int, Shown]) -> Shown:
        """In progress while any row wants it, else queued while any wants that, else finished as the row whose run
        ended last."""
        for state in SENT[::-1]:
            if wanting := [row for row in group if desired[row.pk].state == state]:
                return Shown(state, row=wanting[-1])
        last = max(group, key=lambda row: self._ended_at(row, runs.get(row.run_id)))
        return desired[last.pk]

    def _desired(self, row: ReviewEntry, run: Run | None) -> Shown:
        """What ``row`` alone should show, from its run."""
        if row.superseded:
            return Shown(ReviewEntryState.FINISHED, ReviewOutcome.SUPERSEDED, row)
        if run is None or run.status in RunStatus.terminal():
            if row.sent_state == ReviewEntryState.UNSENT and (run is None or row.started_at is None):
                return Shown(ReviewEntryState.ABSENT, row=row)
            outcome = ReviewOutcome.NOT_STARTED if run is None else self._outcome(row, run)
            return Shown(ReviewEntryState.FINISHED, outcome, row)
        if row.started_at is not None:
            return Shown(ReviewEntryState.IN_PROGRESS, row=row)
        return Shown(ReviewEntryState.QUEUED, row=row)

    @staticmethod
    def _outcome(row: ReviewEntry, run: Run) -> ReviewOutcome:
        if run.is_cancelled:
            return ReviewOutcome.STOPPED
        if row.started_at is None:
            return ReviewOutcome.NOT_STARTED
        if run.status == RunStatus.SUCCESSFUL:
            if ALREADY_REVIEWED.search(run.response_text):
                return ReviewOutcome.ALREADY_REVIEWED
            return ReviewOutcome.COMPLETED
        if run.status == RunStatus.WAITING_INPUT:
            return ReviewOutcome.WAITING_INPUT
        return ReviewOutcome.FAILED

    @staticmethod
    def _ended_at(row: ReviewEntry, run: Run | None):
        return run.finished_at if run is not None and run.finished_at is not None else row.updated_at

    def _check(self, entry: ReviewEntry, shown: Shown, runs: dict) -> ReviewCheck:
        run = runs.get(shown.row.run_id) if shown.row is not None else None
        key = shown.outcome or shown.state
        description = DESCRIPTIONS[key]
        if shown.outcome == ReviewOutcome.NOT_STARTED and (reason := self._not_started_reason(run)):
            description = f"{NOT_STARTED}: {reason}"
        return ReviewCheck(
            sha=entry.sha,
            state=CHECK_STATES.get(key, ReviewCheckState.NEUTRAL),
            description=description[:DESCRIPTION_MAX_LENGTH],
            details_url=self._details_url(entry.repo_id, run),
        )

    @staticmethod
    def _not_started_reason(run: Run | None) -> str:
        """The first line of what a run that never started said: the note its guard posted, or the reason it is safe
        to tell; blank when there is none."""
        from sessions.inbox.merge_request_jobs import MergeRequestJobs

        if run is None:
            return ""
        text = (
            (MergeRequestJobs.caller_failure_message(run) or "")
            if run.status == RunStatus.FAILED
            else run.response_text
        )
        return next((line.strip() for line in text.splitlines() if line.strip()), "")

    def _details_url(self, repo_id: str, run: Run | None) -> str | None:
        """The run on its session page, unless the repository turned session links off."""
        from sessions.merge_request_runs.starter import RunStarter

        if run is None or not resolve_features(site=site_settings.snapshot(), repo=self._config(repo_id)).session_link:
            return None
        return RunStarter.session_url(run.session_id) + f"#run-{run.pk}"

    def _head(self, entry: ReviewEntry) -> str | None:
        """The head of ``entry``'s merge request; ``None`` when it can't be read now. A merge request that is gone
        marks an entry never sent absent; one sent stays for its run's end to finish."""
        try:
            sha = self.client.get_merge_request(entry.repo_id, entry.merge_request_iid).sha
        except PLATFORM_ERRORS as err:
            if not is_not_found(err):
                raise
            logger.info("Merge request %s!%s is gone", entry.repo_id, entry.merge_request_iid)
            if entry.sent_state == ReviewEntryState.UNSENT:
                self._mark_absent([entry.pk])
            return None
        if not sha:
            logger.warning("Merge request %s!%s has no head commit yet", entry.repo_id, entry.merge_request_iid)
        return sha or None

    def _config(self, repo_id: str) -> RepositoryConfig:
        if repo_id not in self._configs:
            self._configs[repo_id] = RepositoryConfig.get_config(repo_id, repo_client=self.client)
        return self._configs[repo_id]

    @staticmethod
    def _mark_absent(pks: Iterable[int], *, reaction_owed: bool = False) -> None:
        ReviewEntry.objects.filter(pk__in=list(pks)).exclude(sent_state__in=ReviewEntryState.terminal()).update(
            sent_state=ReviewEntryState.ABSENT,
            updated_at=timezone.now(),
            **({"reaction_owed": True} if reaction_owed else {}),
        )

    @staticmethod
    def _log_refused(repo_id: str, refused: ReviewCheckRefused, *, seen: set[str], what: str) -> None:
        """At ERROR once per repository and process in ``seen``: an operator can grant the permission."""
        if repo_id in seen:
            logger.info("The git platform refused the %s on %s again: %s", what, repo_id, refused)
            return
        seen.add(repo_id)
        logger.error("Reviews on %s show no %s: %s", repo_id, what, refused)
