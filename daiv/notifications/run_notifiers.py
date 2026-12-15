from __future__ import annotations

import logging
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, NamedTuple

from django.db import IntegrityError
from django.db.models import Count, Q, Sum
from django.urls import reverse
from django.utils.translation import gettext as _

from codebase.authorization import viewable_repo_ids
from notifications.audience import (
    fallback_line,
    is_fallback,
    is_service_account_run,
    reader_why,
    resolve_audience,
    subscriber_line,
)
from notifications.channels.registry import enabled_channel_types
from notifications.choices import EnvelopeStatus
from notifications.models import RunAudience
from notifications.policy import (
    NOTIFY_WORTHY_STATUSES,
    batch_status_tone,
    envelope_tone,
    is_schedule_run,
    notification_source_for_run,
    notifies,
    notify_worthy,
    status_severity,
    within_relevance_window,
)
from notifications.services import notify

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from datetime import datetime
    from decimal import Decimal

    from accounts.models import User

logger = logging.getLogger("daiv.notifications")


class BatchRow(NamedTuple):
    """One sibling's row in a batch rollup."""

    repo: str
    started_at: datetime | None
    finished_at: datetime | None
    status: str
    summary: str

    COLUMNS = ("repo_id", "started_at", "finished_at", "envelope__status", "envelope__summary")

    @classmethod
    def from_values(cls, row: dict) -> BatchRow:
        """Built by column name, not position: ``status`` and ``summary`` are adjacent strings a
        positional splat would swap silently."""
        return cls(
            repo=row["repo_id"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            status=row["envelope__status"] or "",
            summary=row["envelope__summary"] or "",
        )


def _summarize_repos(repo_ids: list[str], limit: int = 3) -> str:
    if not repo_ids:
        return ""
    if len(repo_ids) <= limit:
        return ", ".join(repo_ids)
    head = ", ".join(repo_ids[:limit])
    return _("%(repos)s and %(remaining)d more") % {"repos": head, "remaining": len(repo_ids) - limit}


# Each recipient's Notification row stores its own copy of context — keep these small.
ACTIONABLE_CONTEXT_LIMIT = 5
NOTABLE_RUNS_CONTEXT_LIMIT = 5
MERGE_REQUEST_URLS_CONTEXT_LIMIT = 5


def _actionable_context(envelope) -> tuple[list[dict], int]:
    """The findings a channel renders, plus how many were left off.

    Only the human-readable triple travels, never an item's other stored keys.
    """
    items = envelope.actionable or []
    head = [
        # ``or ""`` and not a ``.get`` default: a stored JSON null is a present key, and ``str(None)``
        # renders the word "None" past every ``if ref`` guard downstream.
        {"kind": str(item.get("kind") or ""), "label": str(item.get("label") or ""), "ref": str(item.get("ref") or "")}
        for item in items[:ACTIONABLE_CONTEXT_LIMIT]
    ]
    return head, len(items) - len(head)


def _session_merge_request_links(session) -> list[dict[str, str]]:
    """The session's merge request links, or none when reading them fails, so the message still goes out."""
    try:
        return session.merge_request_links()
    except Exception:
        logger.exception("Could not read the merge requests of session %s; sending without them", session.pk)
        return []


def _merge_request_urls_context(recipient, links: list[dict[str, str]]) -> dict:
    """The merge request URLs on repositories ``recipient`` can read, as the keys a channel renders: the first
    ``MERGE_REQUEST_URLS_CONTEXT_LIMIT`` and how many more. Empty when there are none or the read check fails, so
    the message still goes out."""
    if not links:
        return {}
    try:
        readable = viewable_repo_ids(recipient, {link["repo_id"] for link in links})
    except Exception:
        logger.exception(
            "Could not check which merge requests recipient pk=%s can read; sending without them",
            getattr(recipient, "pk", None),
        )
        return {}
    urls = [link["url"] for link in links if link["repo_id"] in readable]
    if not urls:
        return {}
    head = urls[:MERGE_REQUEST_URLS_CONTEXT_LIMIT]
    return {"merge_request_urls": head, "merge_request_urls_overflow": len(urls) - len(head)}


def _notable_runs_context(rows: list[BatchRow]) -> tuple[list[dict], int]:
    """The batch's notable siblings, worst first, as the rows a channel renders.

    One row per *run*, not per finding: nesting a 20-repo batch's findings would cap most of them
    away and leave the clean repos indistinguishable. The link carries the drill-down.
    """
    notable = sorted(
        (row for row in rows if notify_worthy(row.status)), key=lambda r: (status_severity(r.status), r.repo)
    )
    head = [
        {"kind": str(EnvelopeStatus(row.status).label), "label": row.repo, "ref": " ".join(row.summary.split())}
        for row in notable[:NOTABLE_RUNS_CONTEXT_LIMIT]
    ]
    return head, len(notable) - len(head)


def _batch_duration(rows: list[BatchRow]) -> float | None:
    """Wall-clock span from earliest start to latest finish across the batch."""
    spans = [(r.started_at, r.finished_at) for r in rows if r.started_at and r.finished_at]
    if not spans:
        return None
    return (max(end for _, end in spans) - min(start for start, _ in spans)).total_seconds()


def resolve_recipients(run) -> dict[int, object]:
    """Who hears ``run``: a service account's run, its schedule runs included, its stored audience; a schedule run a
    person owns, its owner and subscribers; any other run the person who started it."""
    if is_service_account_run(run):
        return {member.pk: member for member in resolve_audience(run)}
    if is_schedule_run(run) and not run.session.scheduled_job.user.is_service_account:
        schedule = run.session.scheduled_job
        recipients: dict[int, object] = {schedule.user_id: schedule.user}
        for sub in schedule.subscribers.all():
            recipients.setdefault(sub.pk, sub)
        return recipients
    if run.user is not None:
        return {run.user.pk: run.user}
    return {}


def resolve_batch_recipients(run, siblings) -> Mapping[int, object]:
    """Who hears the rollup of ``run``'s batch: for a service account's batch, everyone who hears one of its runs
    worth a look."""
    if not is_service_account_run(run):
        return resolve_recipients(run)
    return AccountBatch(siblings).recipients()


_USAGE_COLUMNS = ("input_tokens", "output_tokens", "total_tokens", "cost_usd")


def _usage_sum(values: Iterable[int | Decimal | None]) -> int | Decimal | None:
    present = [value for value in values if value is not None]
    return sum(present) if present else None


class AccountBatch:
    """A service account's batch as its audience hears it: each member's rollup covers only the runs whose audience
    holds them, so no rollup names another member's repository, counts or spend (REQ-22)."""

    def __init__(self, siblings):
        self.members: dict[int, User] = {}
        for sibling in siblings.select_related("user"):
            for member in resolve_audience(sibling):
                self.members.setdefault(member.pk, member)
        self._runs = {row["pk"]: row for row in siblings.values("pk", *BatchRow.COLUMNS, *_USAGE_COLUMNS)}
        self._heard: dict[int, dict[int, bool]] = defaultdict(dict)
        audience = RunAudience.objects.filter(run_id__in=list(self._runs)).values_list("run_id", "user_id", "fallback")
        for run_id, user_id, fallback in audience:
            self._heard[user_id][run_id] = fallback

    def _slice(self, member_pk: int) -> list[tuple[dict, bool]]:
        """The runs ``member_pk`` hears, by pk, each with whether they hear it as a fallback admin."""
        heard = self._heard[member_pk]
        return [(self._runs[pk], heard[pk]) for pk in sorted(heard)]

    def recipients(self) -> dict[int, User]:
        """The members who hear at least one run worth a look."""
        return {
            pk: member
            for pk, member in self.members.items()
            if any(notify_worthy(values["envelope__status"] or "") for values, _ in self._slice(pk))
        }

    def why(self, account: User, member_pk: int) -> str:
        """The subscriber line over the member's subscribed repositories, then the fallback line over the rest."""
        slice_ = self._slice(member_pk)
        subscribed = sorted({values["repo_id"] for values, fallback in slice_ if not fallback})
        fallen = sorted({values["repo_id"] for values, fallback in slice_ if fallback})
        lines = []
        if subscribed:
            lines.append(subscriber_line(account, _summarize_repos(subscribed)))
        if fallen:
            lines.append(fallback_line(account, _summarize_repos(fallen), many=len(fallen) > 1))
        return " ".join(lines)

    def payload(self, run, member_pk: int) -> tuple[str, str, dict]:
        """The member's rollup: counts, notable runs, duration, tokens and cost of their runs only."""
        runs = [values for values, _ in self._slice(member_pk)]
        rows = [BatchRow.from_values(values) for values in runs]
        statuses = Counter(row.status for row in rows)
        agg = {
            "found": statuses[EnvelopeStatus.FOUND_ISSUES],
            "needs": statuses[EnvelopeStatus.NEEDS_ATTENTION],
            "needs_input": statuses[EnvelopeStatus.NEEDS_INPUT],
            "failed": statuses[EnvelopeStatus.FAILED],
            "clear": statuses[EnvelopeStatus.ALL_CLEAR],
        }
        notable = sum(1 for row in rows if notify_worthy(row.status))
        cost = _usage_sum(values["cost_usd"] for values in runs)
        usage = {
            "input_tokens": _usage_sum(values["input_tokens"] for values in runs),
            "output_tokens": _usage_sum(values["output_tokens"] for values in runs),
            "total_tokens": _usage_sum(values["total_tokens"] for values in runs),
            "cost_usd": float(cost) if cost is not None else None,
        }
        return _render_batch_payload(run, rows, len(rows), agg, notable, usage)


def _account_subject(run, status: str, count: int) -> str:
    params = {"account": run.user.name, "repo": run.repo_id, "count": count}
    if status == EnvelopeStatus.FOUND_ISSUES:
        return _("%(account)s found %(count)d issue(s) on %(repo)s") % params
    if status == EnvelopeStatus.NEEDS_ATTENTION:
        return _("%(account)s needs attention on %(repo)s") % params
    if status == EnvelopeStatus.NEEDS_INPUT:
        return _("%(account)s needs input on %(repo)s") % params
    if status == EnvelopeStatus.FAILED:
        return _("%(account)s failed on %(repo)s") % params
    if status == EnvelopeStatus.ALL_CLEAR:
        return _("%(account)s finished on %(repo)s") % params
    raise ValueError(f"unexpected notify-worthy envelope status {status!r}")


def _render_payload(run, envelope) -> tuple[str, str, dict]:
    from sessions.models import RunStatus

    is_account = is_service_account_run(run)
    is_schedule = is_schedule_run(run)
    repo = run.repo_id
    name = run.session.scheduled_job.name if is_schedule else ""
    owner = str(run.session.scheduled_job.user) if is_schedule else ""
    status = envelope.status
    count = envelope.count

    # The caller gates on notifies() first, which lets an all-clear through only for a run a CI failure woke;
    # an unmatched status would leave subject unbound, so the else raises instead of guessing.
    if is_account:
        subject = _account_subject(run, status, count)
    elif is_schedule:
        params = {"name": name, "owner": owner, "repo": repo, "count": count}
        if status == EnvelopeStatus.FOUND_ISSUES:
            subject = _("'%(name)s' found %(count)d issue(s) on %(repo)s — %(owner)s") % params
        elif status == EnvelopeStatus.NEEDS_ATTENTION:
            subject = _("'%(name)s' needs attention on %(repo)s — %(owner)s") % params
        elif status == EnvelopeStatus.NEEDS_INPUT:
            subject = _("'%(name)s' is waiting for an answer on %(repo)s — %(owner)s") % params
        elif status == EnvelopeStatus.FAILED:
            subject = _("'%(name)s' failed on %(repo)s — %(owner)s") % params
        elif status == EnvelopeStatus.ALL_CLEAR:
            subject = _("'%(name)s' finished on %(repo)s — %(owner)s") % params
        else:
            raise ValueError(f"unexpected notify-worthy envelope status {status!r}")
    else:
        params = {"repo": repo, "count": count}
        if status == EnvelopeStatus.FOUND_ISSUES:
            subject = _("Agent run on %(repo)s found %(count)d issue(s)") % params
        elif status == EnvelopeStatus.NEEDS_ATTENTION:
            subject = _("Agent run on %(repo)s needs attention") % params
        elif status == EnvelopeStatus.NEEDS_INPUT:
            subject = _("Agent run on %(repo)s is waiting for your answer") % params
        elif status == EnvelopeStatus.FAILED:
            subject = _("Agent run on %(repo)s failed") % params
        elif status == EnvelopeStatus.ALL_CLEAR:
            subject = _("Agent run on %(repo)s finished") % params
        else:
            raise ValueError(f"unexpected notify-worthy envelope status {status!r}")

    body = envelope.summary or subject
    findings, findings_overflow = _actionable_context(envelope)

    context = {
        # Pill/attachment tone is driven by the envelope (what the run found), not the run's own
        # success — a found-issues run succeeds yet must not render green. is_successful stays for
        # legacy renderers as a fallback when status_tone is absent.
        "status_tone": envelope_tone(status),
        "status": run.status,
        "status_label": envelope.get_status_display(),
        "envelope_status": status,
        # The classifier's own words, keyed separately from ``body`` (which falls back to the subject)
        # so a channel can tell "no summary" from "a summary that happens to repeat the subject".
        "summary": envelope.summary,
        "actionable": findings,
        "actionable_overflow": findings_overflow,
        "is_successful": run.status == RunStatus.SUCCESSFUL,
        "trigger_label": run.get_trigger_type_display(),
        "trigger_name": name,
        "trigger_owner": owner,
        "repo_id": repo,
        "duration_seconds": run.duration,
        "input_tokens": run.input_tokens,
        "output_tokens": run.output_tokens,
        "total_tokens": run.total_tokens,
        "cost_usd": float(run.cost_usd) if run.cost_usd is not None else None,
    }
    return subject, body, context


def _render_batch_payload(
    run, rows: list[BatchRow], total: int, agg: dict, notable: int, usage: dict
) -> tuple[str, str, dict]:
    is_schedule = is_schedule_run(run)
    repo_ids = sorted({r.repo for r in rows if r.repo})
    name = run.session.scheduled_job.name if is_schedule else ""
    owner = str(run.session.scheduled_job.user) if is_schedule else ""

    if is_schedule:
        params = {"name": name, "owner": owner, "notable": notable, "total": total}
        subject = _("'%(name)s' batch: %(notable)d/%(total)d need a look — %(owner)s") % params
    elif is_service_account_run(run):
        params = {"account": run.user.name, "notable": notable, "total": total, "repos": _summarize_repos(repo_ids)}
        subject = _("%(account)s's batch: %(notable)d/%(total)d need a look — %(repos)s") % params
    else:
        repo_summary = _summarize_repos(repo_ids)
        params = {"notable": notable, "total": total, "repos": repo_summary}
        # A webhook/API batch has no name or owner to identify it, so name the repos in the subject.
        if repo_summary:
            subject = _("Agent run batch: %(notable)d/%(total)d need a look — %(repos)s") % params
        else:
            subject = _("Agent run batch: %(notable)d/%(total)d need a look") % params

    if is_service_account_run(run):
        body = _(
            "%(total)d of %(account)s's runs on your repositories: %(found)d found issues, %(needs_input)d waiting for "
            "input, %(needs)d need attention, %(failed)d failed, %(clear)d all-clear."
        ) % {**agg, "total": total, "account": run.user.name}
    else:
        body = _(
            "%(found)d found issues, %(needs_input)d waiting for input, %(needs)d need attention, %(failed)d failed, "
            "%(clear)d all-clear (of %(total)d runs)."
        ) % {**agg, "total": total}

    notable_runs, notable_runs_overflow = _notable_runs_context(rows)

    context = {
        "notable_runs": notable_runs,
        "notable_runs_overflow": notable_runs_overflow,
        "found_count": agg["found"],
        "needs_attention_count": agg["needs"],
        "needs_input_count": agg["needs_input"],
        "failed_count": agg["failed"],
        "all_clear_count": agg["clear"],
        "notable_count": notable,
        "total": total,
        "status_label": _("Needs attention"),
        "status_tone": batch_status_tone(notable, total),
        "trigger_label": run.get_trigger_type_display(),
        "trigger_name": name,
        "trigger_owner": owner,
        "repo_id": repo_ids[0] if len(repo_ids) == 1 else "",
        "repo_ids": repo_ids,
        "duration_seconds": _batch_duration(rows),
        "batch_id": str(run.batch_id),
        "input_tokens": usage["input_tokens"],
        "output_tokens": usage["output_tokens"],
        "total_tokens": usage["total_tokens"],
        "cost_usd": usage["cost_usd"],
    }
    return subject, body, context


def notification_exists(recipient, source_type: str, source_id: str, event_type) -> bool:
    from notifications.models import Notification

    return Notification.objects.filter(
        recipient=recipient, source_type=source_type, source_id=source_id, event_type=event_type
    ).exists()


def deliver_to_recipients(
    recipients,
    *,
    source_type: str,
    source_id: str,
    event_type,
    subject,
    body,
    link_url,
    channels,
    context,
    session=None,
) -> None:
    """Create one notification per recipient, keyed on (source_type, source_id, event_type).

    At-least-once-then-deduped: the unique constraint makes a repeat insert raise IntegrityError. A row
    already present under the same key is the benign dedup (raced or re-driven); its absence is a real
    bug. The existence check reuses the insert's key so the two can't diverge. One recipient's failure
    never blocks the others. A service account is never a recipient: nobody reads its notifications.

    ``session``, the one the notification is about, adds to each recipient's context the URLs of its merge requests
    (:meth:`~sessions.models.Session.merge_request_links`) on repositories that recipient can read; ``None`` leaves
    the context as given.
    """
    merge_request_links = _session_merge_request_links(session) if session is not None else []
    for recipient in recipients:
        pk = getattr(recipient, "pk", None)
        if getattr(recipient, "is_service_account", False):
            logger.warning("Skipped a notification for %s=%s to service account pk=%s", source_type, source_id, pk)
            continue
        try:
            notify(
                recipient=recipient,
                event_type=event_type,
                source_type=source_type,
                source_id=source_id,
                subject=subject,
                body=body,
                link_url=link_url,
                channels=channels,
                context={**context, **_merge_request_urls_context(recipient, merge_request_links)},
            )
        except IntegrityError:
            key = f"{source_type}={source_id}"
            if notification_exists(recipient, source_type, source_id, event_type):
                logger.debug("Notification already exists for %s recipient_pk=%s (raced/re-driven)", key, pk)
            else:
                logger.exception("Unexpected IntegrityError creating notification for %s recipient pk=%s", key, pk)
        except Exception:
            logger.exception("Failed to create notification for %s=%s recipient pk=%s", source_type, source_id, pk)


def deliver_to_audience(members, why_for: Callable[[User], str], *, body: str, context: dict, **key) -> None:
    """:func:`deliver_to_recipients` to each of a service account's ``members``, the body ending with the line
    ``why_for`` gives that member, which the context carries as ``why``; ``key`` is the rest of its arguments."""
    for member in members:
        why = why_for(member)
        deliver_to_recipients([member], body=f"{body}\n\n{why}", context={**context, "why": why}, **key)


def _handle_account_batch(run, siblings, total: int) -> None:
    """One rollup per member of a service account's batch audience who hears a run worth a look, over their runs."""
    batch = AccountBatch(siblings)
    recipients = batch.recipients()
    if not recipients:
        logger.warning(
            "Run batch %s completed with no resolvable recipients (run_pk=%s, total=%d)", run.batch_id, run.pk, total
        )
        return
    channels = enabled_channel_types()
    link_url = f"{reverse('session_list')}?batch={run.batch_id}"
    source_type, source_id, event_type = notification_source_for_run(run, total)
    for pk, member in recipients.items():
        subject, body, context = batch.payload(run, pk)
        deliver_to_audience(
            [member],
            lambda reader: batch.why(run.user, reader.pk),
            body=body,
            context=context,
            source_type=source_type,
            source_id=source_id,
            event_type=event_type,
            subject=subject,
            link_url=link_url,
            channels=channels,
        )


def _handle_batch_completion(run, siblings, total: int) -> None:
    """Emit one rollup once every sibling in the batch is classified (has an envelope)."""
    classified = siblings.filter(envelope__isnull=False).count()
    if classified < total:
        return

    agg = siblings.aggregate(
        found=Count("id", filter=Q(envelope__status=EnvelopeStatus.FOUND_ISSUES)),
        needs=Count("id", filter=Q(envelope__status=EnvelopeStatus.NEEDS_ATTENTION)),
        needs_input=Count("id", filter=Q(envelope__status=EnvelopeStatus.NEEDS_INPUT)),
        failed=Count("id", filter=Q(envelope__status=EnvelopeStatus.FAILED)),
        clear=Count("id", filter=Q(envelope__status=EnvelopeStatus.ALL_CLEAR)),
        # Counted off the predicate, not summed from the per-status counts above: a new
        # notify-worthy status would leave that sum at zero and silently dismiss the batch.
        notable=Count("id", filter=Q(envelope__status__in=NOTIFY_WORTHY_STATUSES)),
        total_input_tokens=Sum("input_tokens"),
        total_output_tokens=Sum("output_tokens"),
        total_total_tokens=Sum("total_tokens"),
        total_cost_usd=Sum("cost_usd"),
    )
    notable = agg["notable"]
    if notable == 0 or run.effective_muted:
        return
    if is_service_account_run(run):
        _handle_account_batch(run, siblings, total)
        return

    recipients = resolve_batch_recipients(run, siblings)
    if not recipients:
        logger.warning(
            "Run batch %s completed with no resolvable recipients (run_pk=%s, total=%d)", run.batch_id, run.pk, total
        )
        return

    channels = enabled_channel_types()
    rows = [BatchRow.from_values(row) for row in siblings.values(*BatchRow.COLUMNS)]
    usage = {
        "input_tokens": agg["total_input_tokens"],
        "output_tokens": agg["total_output_tokens"],
        "total_tokens": agg["total_total_tokens"],
        "cost_usd": float(agg["total_cost_usd"]) if agg["total_cost_usd"] is not None else None,
    }
    subject, body, context = _render_batch_payload(run, rows, total, agg, notable, usage)
    link_url = f"{reverse('session_list')}?batch={run.batch_id}"
    source_type, source_id, event_type = notification_source_for_run(run, total)

    deliver_to_recipients(
        recipients.values(),
        source_type=source_type,
        source_id=source_id,
        event_type=event_type,
        subject=subject,
        body=body,
        link_url=link_url,
        channels=channels,
        context=context,
    )


def emit_run_notification(run, envelope) -> None:
    """Notify recipients when a Run is classified, driven by the envelope (not raw status).

    Chat is never classified, so no chat special-case is needed. all-clear is silent, except for a run a CI failure
    woke; found-issues / needs-attention / needs-input / failed notify unless muted, within the relevance window,
    except where ``notifies()`` says otherwise.
    Delivery is at-least-once-then-deduped (the per-run unique constraint + the re-drive backstop).
    """
    from sessions.models import Run

    # Relevance window first: a coverage-widening deploy must not retro-blast pre-feature runs.
    if not within_relevance_window(run.finished_at):
        return

    if run.batch_id is not None:
        siblings = Run.objects.by_batch(run.batch_id)
        total = siblings.count()
        if total > 1:
            _handle_batch_completion(run, siblings, total)
            return

    if not notifies(run, envelope.status) or run.effective_muted:
        return

    recipients = resolve_recipients(run)
    if not recipients:
        # Matches the batch path: a notify-worthy run with no resolvable recipient (e.g. a webhook run
        # whose external actor has no DAIV account) is a dropped notification worth surfacing to ops.
        logger.warning(
            "Notify-worthy run %s (%s, envelope=%s) has no resolvable recipient; nothing delivered",
            run.pk,
            run.trigger_type,
            envelope.status,
        )
        return

    channels = enabled_channel_types()
    subject, body, context = _render_payload(run, envelope)
    source_type, source_id, event_type = notification_source_for_run(run, total=1)
    key = {
        "source_type": source_type,
        "source_id": source_id,
        "event_type": event_type,
        "subject": subject,
        "link_url": reverse("session_detail", kwargs={"thread_id": run.session_id}),
        "channels": channels,
        "session": run.session,
    }

    if is_service_account_run(run):
        fallback = is_fallback(run)
        deliver_to_audience(
            recipients.values(),
            lambda reader: reader_why(run.user, run.repo_id, reader, fallback=fallback),
            body=body,
            context=context,
            **key,
        )
    else:
        deliver_to_recipients(recipients.values(), body=body, context=context, **key)
