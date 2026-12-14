"""What a session will do next, for the "Up next" section that ends its page.

``groups`` are the runs still to start, in the order they will: a run the drain promoted that no worker started yet
(``starting``), then one per branch and requester for the pending events that will wake a run, split where a builtin
slash command runs alone (``sessions.inbox.splits.RequestSplits``) and ordered by their oldest event as the drain takes
them, a leg follow-up's in its own run, then the job runs ``sessions.queue`` holds, which a run's end releases only
after it drained the inbox (``run_ended`` goes out before ``run_finished``, and a chat turn's end sends no
``run_finished``). Each group holds the bubbles of the requests that start it and the remembered events its run will be
told. ``told`` holds the remembered events no group will take, one block per branch. What the drain would decide for a
pending event is shown now, through the drain's own rules: an event a newer one of its subject replaces is left out, a
request that follows the session is on its branch, and a waking event the policy quiets is a remembered line with its
reason.

Runs the page already shows as waiting (``SessionActivity.waiting``) are left out, so nothing shows twice.
"""

from __future__ import annotations

from operator import itemgetter
from typing import TYPE_CHECKING, Any

from django.db.models import Q

from asgiref.sync import sync_to_async

from sessions.executor.lock import session_activity
from sessions.inbox.kinds import OWN_RUN_KINDS, PERSON_KINDS
from sessions.inbox.next_runs import NextRuns
from sessions.inbox.pending import PendingEvents
from sessions.inbox.policy import WakePolicy
from sessions.inbox.render import EventText
from sessions.inbox.requester import Requester
from sessions.inbox.splits import RequestSplits
from sessions.inbox_display import bubble, run_bubble
from sessions.models import EventState, InboxEvent, RunStatus
from sessions.transcript import inbox_event_entry

if TYPE_CHECKING:
    from collections.abc import Sequence

    from accounts.models import User
    from sessions.executor.lock import SessionActivity
    from sessions.models import Run, Session


def up_next_payload(
    session: Session, runs: Sequence[Run], viewer: User, activity: SessionActivity | None = None
) -> dict[str, Any] | None:
    """``session``'s Up next for ``viewer``, from its chronologically ordered ``runs`` (the unfinished ones suffice)
    and their ``activity`` when the caller has it; ``None`` when nothing is pending. SYNC ONLY."""
    waiting = set((activity or session_activity(session, runs)).waiting)
    starting = [run for run in runs if run.status == RunStatus.READY and run not in waiting]
    inbox_runs = [run for run in NextRuns(session).queued().select_related("user") if run not in waiting]
    inbox_ids = {run.pk for run in inbox_runs}
    hidden = {run.pk for run in waiting}
    events = list(
        InboxEvent.objects
        .filter(Q(state=EventState.PENDING) | Q(state=EventState.TAKEN, run__in=starting), session=session)
        .select_related("author")
        .order_by("created_at", "id")
    )
    queued = {run.pk: run for run in runs if run.status == RunStatus.QUEUED}
    follow_ups = {
        event.run_id: queued[event.run_id]
        for event in events
        if event.kind in OWN_RUN_KINDS and event.run_id is not None and event.run_id in queued
    }
    not_jobs = inbox_ids | follow_ups.keys()
    jobs = [run for run in queued.values() if run.pk not in not_jobs and run not in waiting]

    groups = [_starting_group(run, events, viewer) for run in starting]

    by_id = {run.pk: run for run in inbox_runs}
    by_key: dict[tuple[str, Requester], Run] = {}
    for run in inbox_runs:
        by_key.setdefault((run.ref, Requester.of_run(run)), run)
    pending = PendingEvents(session, [event for event in events if event.state == EventState.PENDING])
    survivors = pending.newest_of_each_subject()
    reasons = WakePolicy(session).quiet_reasons_now(survivors)
    asks: dict[Any, tuple[str, Requester, list[InboxEvent]]] = {}
    remembered: list[tuple[InboxEvent, str, str | None]] = []
    for event in survivors:
        ref, reason = pending.branch_of(event), reasons.get(event.pk)
        if not event.wake or reason is not None:
            remembered.append((event, ref, reason))
            continue
        if event.run_id in hidden:
            continue
        requester = Requester.of_event(event, session)
        run = by_id.get(event.run_id)
        if (follow_up := follow_ups.get(event.run_id)) is not None:
            run = follow_up
        elif run is None or run.ref != ref:
            run = by_key.get((ref, requester)) or run
        key = run.pk if run is not None else (ref, requester)
        asks.setdefault(key, (ref, requester, []))[2].append(event)
    position = {event.pk: index for index, event in enumerate(events)}
    inbox_groups: list[tuple[int, str, bool, dict[str, Any]]] = []
    for key, (ref, requester, asked) in asks.items():
        run = by_id.get(key) or follow_ups.get(key)
        user = run.user if run is not None else requester.user(session, asked)
        splits = RequestSplits(asked)
        held = splits.holding(run.pk) if run is not None else None
        for index, requests in enumerate(splits.splits):
            holder = run if index == held else None
            group = _group(holder, user, viewer, bubbles=[bubble(event) for event in requests], asked=requests)
            inbox_groups.append((position[requests[0].pk], ref, RequestSplits.takes_context(requests[0]), group))
    inbox_groups.sort(key=itemgetter(0))
    groups.extend(group for *_, group in inbox_groups)
    groups.extend(_group(run, run.user, viewer, bubbles=[run_bubble(run)]) for run in jobs)

    told: dict[str, list[dict[str, Any]]] = {}
    for event, ref, reason in remembered:
        entry = inbox_event_entry(event, reason=reason)
        group = next((group for _, branch, context, group in inbox_groups if context and ref in ("", branch)), None)
        if group is not None:
            group["told"].append(entry)
        else:
            told.setdefault("" if ref in ("", session.ref) else ref, []).append(entry)

    if not groups and not told:
        return None
    return {"groups": groups, "told": [{"branch": branch, "lines": lines} for branch, lines in told.items()]}


aup_next_payload = sync_to_async(up_next_payload)


def _starting_group(run: Run, events: list[InboxEvent], viewer: User) -> dict[str, Any]:
    taken = [event for event in events if event.run_id == run.pk and event.state == EventState.TAKEN]
    group = _group(
        run,
        run.user,
        viewer,
        bubbles=[bubble(event) for event in taken if event.wake] or [run_bubble(run)],
        asked=taken,
        starting=True,
    )
    group["told"] = [inbox_event_entry(event) for event in taken if not event.wake]
    return group


def _group(
    run: Run | None,
    user: User | None,
    viewer: User,
    *,
    bubbles: list[dict[str, Any]],
    asked: Sequence[InboxEvent] = (),
    starting: bool = False,
) -> dict[str, Any]:
    person = next((event for event in asked if event.kind in PERSON_KINDS), None)
    return {
        "run_id": str(run.pk) if run is not None else "",
        "who": (user.name if user is not None else "") or (EventText(person).author_name() if person else ""),
        "is_viewer": user is not None and user.pk == viewer.pk,
        "starting": starting,
        "bubbles": bubbles,
        "told": [],
    }
