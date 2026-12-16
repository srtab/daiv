"""Whether a CI or delegation event may wake the agent when a run takes it (FR-033).

A person's request (a chat message, a mention, a follow-up job) and a coordinator's leg follow-up always wake it. A CI
failure or a finished delegated batch does not once ``MAX_SYSTEM_RUNS_IN_A_ROW`` runs DAIV started itself
(``RunQuerySet.with_daiv_started``) followed each other with no run a person started in between: the event is then
only remembered, with the reason recorded, and the session's owner is told once per streak
(:meth:`WakePolicy.report_run_limit`). A leg follow-up's run is one DAIV started, so CI failures after it stay limited;
a leg's first run is not, which ``SessionOrigin.daiv_authored`` leaves out, as transcript authorship and classification
also read it.

A CI failure, alone, doesn't wake the session of a service account that is inactive either
(:meth:`WakePolicy.account_inactive`). The finished delegated batch of one still does: its run completes a job taken
while the account was active.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db.models import Q

from asgiref.sync import sync_to_async

from sessions.inbox.kinds import GATED_KINDS
from sessions.models import EventKind, InboxEvent, MergeRequestOwnership, QuietReason, Run, RunStatus, Session
from sessions.signal_defs import inbox_paused

if TYPE_CHECKING:
    import uuid
    from collections.abc import Iterable
    from datetime import datetime

MAX_SYSTEM_RUNS_IN_A_ROW = 3


class WakePolicy:
    """The wake rules of one session: whether an event may wake its agent, and the notice when the limit blocks one."""

    def __init__(self, session: Session):
        self.session = session

    def may_wake(self, kind: str) -> QuietReason | None:
        """Why an event of ``kind`` may not wake the session's agent, or ``None`` when it may. SYNC ONLY."""
        return self._gate() if kind in GATED_KINDS else None

    async def amay_wake(self, kind: str) -> QuietReason | None:
        return await sync_to_async(self.may_wake)(kind)

    def account_inactive(self) -> bool:
        """Whether the session belongs to an inactive service account, for which DAIV starts no CI fix. SYNC ONLY."""
        account = self.session.service_account
        return account is not None and not account.is_active

    async def aaccount_inactive(self) -> bool:
        return await sync_to_async(self.account_inactive)()

    def quiet_reasons_now(self, events: Iterable[InboxEvent]) -> dict[uuid.UUID, QuietReason]:
        """Why the drain would keep each of ``events`` from waking the session if it ran now, by event pk; an event it
        would wake, or that was never going to wake it, is left out. A fixed number of queries, however many events.
        SYNC ONLY.
        """
        waking = [event for event in events if event.wake]
        failures = [event for event in waking if event.kind == EventKind.CI_FAILED]
        if failures and self.account_inactive():
            reasons = dict.fromkeys((event.pk for event in failures), QuietReason.ACCOUNT_INACTIVE)
        else:
            stopped = self._stopped_ci(failures)
            reasons = dict.fromkeys(
                (event.pk for event in failures if self._merge_request(event) in stopped), QuietReason.WATCH_OFF
            )
        gated = [event.pk for event in waking if event.kind in GATED_KINDS and event.pk not in reasons]
        if gated and (reason := self._gate()) is not None:
            reasons.update(dict.fromkeys(gated, reason))
        return reasons

    def system_runs_in_a_row(self) -> int:
        """How many of the session's latest runs DAIV started itself, counted back to the last one a person started.

        A QUEUED next run has not been dispatched, and its trigger type is provisional, so it does not count.
        """
        latest = (
            Run.objects
            .filter(session=self.session)
            .exclude(status=RunStatus.QUEUED)
            .with_daiv_started()
            .order_by("-created_at")
            .values_list("daiv_started", flat=True)[:MAX_SYSTEM_RUNS_IN_A_ROW]
        )
        count = 0
        for by_daiv in latest:
            if not by_daiv:
                break
            count += 1
        return count

    def report_run_limit(self) -> None:
        """Tell the receivers of ``inbox_paused`` that the limit blocked a wake on the session, naming the first event
        the current streak blocked, which is what keeps one streak to one notice. SYNC ONLY."""
        blocked = InboxEvent.objects.filter(session=self.session, reason=QuietReason.RUN_LIMIT)
        if (since := self._last_person_run_at()) is not None:
            blocked = blocked.filter(created_at__gt=since)
        first = blocked.order_by("created_at", "id").first()
        if first is None:
            return
        inbox_paused.send_robust(
            sender=Session,
            session=self.session,
            first_blocked_event_id=str(first.pk),
            runs_in_a_row=MAX_SYSTEM_RUNS_IN_A_ROW,
        )

    async def areport_run_limit(self) -> None:
        await sync_to_async(self.report_run_limit)()

    def _gate(self) -> QuietReason | None:
        if self.system_runs_in_a_row() >= MAX_SYSTEM_RUNS_IN_A_ROW:
            return QuietReason.RUN_LIMIT
        return None

    def _merge_request(self, event: InboxEvent) -> tuple[str, int | None]:
        return event.effective_repo_id(self.session.repo_id), event.merge_request_iid

    def _stopped_ci(self, failures: list[InboxEvent]) -> set[tuple[str, int | None]]:
        """The ``(repo_id, merge_request_iid)`` of the CI ``failures`` whose merge request was closed, or whose watch
        was turned off."""
        failed = {self._merge_request(event) for event in failures if event.merge_request_iid is not None}
        if not failed:
            return set()
        stopped = (
            MergeRequestOwnership.objects
            .filter(repo_id__in={repo_id for repo_id, _ in failed}, merge_request_iid__in={iid for _, iid in failed})
            .filter(Q(closed_at__isnull=False) | Q(watch_enabled=False))
            .values_list("repo_id", "merge_request_iid")
        )
        return set(stopped) & failed

    def _last_person_run_at(self) -> datetime | None:
        return (
            Run.objects
            .filter(session=self.session)
            .exclude(status=RunStatus.QUEUED)
            .with_daiv_started()
            .filter(daiv_started=False)
            .order_by("-created_at")
            .values_list("created_at", flat=True)
            .first()
        )
