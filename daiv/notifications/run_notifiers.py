from __future__ import annotations

import logging
from collections import Counter, defaultdict
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple

from django.db import IntegrityError
from django.urls import reverse
from django.utils import translation
from django.utils.translation import gettext as _

from codebase.authorization import viewable_repo_ids
from core.provider_failures import stored_failure_message
from notifications.audience import fallback_line, is_fallback, reader_why, resolve_audience, subscriber_line
from notifications.channels.registry import enabled_channel_types
from notifications.choices import ChannelType, EnvelopeStatus, EventType
from notifications.models import Notification, RunAudience
from notifications.policy import (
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
    import uuid
    from collections.abc import Callable, Iterable, Mapping, Sequence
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
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    cost_usd: Decimal | None
    failure_kind: str
    failure_provider: str

    COLUMNS = (
        "repo_id",
        "started_at",
        "finished_at",
        "envelope__status",
        "envelope__summary",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cost_usd",
        "failure_kind",
        "failure_provider",
    )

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
            input_tokens=row["input_tokens"],
            output_tokens=row["output_tokens"],
            total_tokens=row["total_tokens"],
            cost_usd=row["cost_usd"],
            failure_kind=row["failure_kind"],
            failure_provider=row["failure_provider"],
        )

    def summary_text(self) -> str:
        """The sibling's summary in the active language, as :func:`_summary_text` says it."""
        return _summary_text(
            self.status, self.summary, stored_failure_message(self.failure_kind, self.failure_provider)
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


def _merge_requests_context(recipient, links: list[dict[str, str]], to_review: dict[str, str] | None) -> dict:
    """The merge request URLs on repositories ``recipient`` can read, as the keys a channel renders: the first
    ``MERGE_REQUEST_URLS_CONTEXT_LIMIT`` of ``links`` and how many more, and ``review_url``, the email button's, for
    ``to_review``. Empty when there are none or the read check fails, so the message still goes out."""
    named = [*links, to_review] if to_review else links
    if not named:
        return {}
    try:
        readable = viewable_repo_ids(recipient, {link["repo_id"] for link in named})
    except Exception:
        logger.exception(
            "Could not check which merge requests recipient pk=%s can read; sending without them",
            getattr(recipient, "pk", None),
        )
        return {}
    context: dict[str, Any] = {}
    if urls := [link["url"] for link in links if link["repo_id"] in readable]:
        head = urls[:MERGE_REQUEST_URLS_CONTEXT_LIMIT]
        context = {"merge_request_urls": head, "merge_request_urls_overflow": len(urls) - len(head)}
    if to_review and to_review["repo_id"] in readable:
        context["review_url"] = to_review["url"]
    return context


def _notable_runs_context(rows: list[BatchRow]) -> tuple[list[dict], int]:
    """The batch's notable siblings, worst first, as the rows a channel renders.

    One row per *run*, not per finding: nesting a 20-repo batch's findings would cap most of them
    away and leave the clean repos indistinguishable. The link carries the drill-down.
    """
    notable = sorted(
        (row for row in rows if notify_worthy(row.status)), key=lambda r: (status_severity(r.status), r.repo)
    )
    head = [
        {"kind": str(EnvelopeStatus(row.status).label), "label": row.repo, "ref": " ".join(row.summary_text().split())}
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
    if run.service_account is not None:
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
    if (account := run.service_account) is None:
        return resolve_recipients(run)
    return AccountBatch(account, siblings).recipients()


def _usage_sum(values: Iterable[int | Decimal | None]) -> int | Decimal | None:
    present = [value for value in values if value is not None]
    return sum(present) if present else None


class AccountBatch:
    """A service account's batch as its audience hears it: each member's rollup covers only the runs whose audience
    holds them, so no rollup names another member's repository, counts or spend."""

    def __init__(self, account: User, siblings):
        self.account = account
        self._runs = {row["pk"]: BatchRow.from_values(row) for row in siblings.values("pk", *BatchRow.COLUMNS)}
        audience = (
            RunAudience.objects.filter(run_id__in=list(self._runs)).select_related("user").order_by("user_id", "run_id")
        )
        stored = list(audience)
        if missing := self._runs.keys() - {row.run_id for row in stored}:
            for sibling in siblings.filter(pk__in=missing).select_related("user"):
                resolve_audience(sibling)
            stored = list(audience.all())
        self.members: dict[int, User] = {row.user_id: row.user for row in stored}
        self._heard: dict[int, dict[uuid.UUID, bool]] = defaultdict(dict)
        for row in stored:
            self._heard[row.user_id][row.run_id] = row.fallback

    def _slice(self, member_pk: int) -> list[tuple[BatchRow, bool]]:
        """The runs ``member_pk`` hears, by pk, each with whether they hear it as a fallback admin."""
        heard = self._heard[member_pk]
        return [(self._runs[pk], heard[pk]) for pk in sorted(heard)]

    def rows(self, member_pk: int) -> list[BatchRow]:
        """The runs ``member_pk`` hears, by pk."""
        return [row for row, _ in self._slice(member_pk)]

    def recipients(self) -> dict[int, User]:
        """The members who hear at least one run worth a look."""
        return {
            pk: member for pk, member in self.members.items() if any(notify_worthy(row.status) for row in self.rows(pk))
        }

    def why(self, member: User) -> str:
        """The subscriber line over the member's subscribed repositories, then the fallback line over the rest."""
        slice_ = self._slice(member.pk)
        subscribed = sorted({row.repo for row, fallback in slice_ if not fallback})
        fallen = sorted({row.repo for row, fallback in slice_ if fallback})
        lines = []
        if subscribed:
            lines.append(subscriber_line(self.account, _summarize_repos(subscribed)))
        if fallen:
            lines.append(fallback_line(self.account, _summarize_repos(fallen), many=len(fallen) > 1))
        return " ".join(lines)


def _account_subject(account: User, repo: str, status: str, count: int) -> str:
    if status == EnvelopeStatus.FOUND_ISSUES:
        template = _("%(account)s found %(count)d issue(s) on %(repo)s")
    elif status == EnvelopeStatus.NEEDS_ATTENTION:
        template = _("%(account)s needs attention on %(repo)s")
    elif status == EnvelopeStatus.NEEDS_INPUT:
        template = _("%(account)s needs input on %(repo)s")
    elif status == EnvelopeStatus.FAILED:
        template = _("%(account)s failed on %(repo)s")
    elif status == EnvelopeStatus.ALL_CLEAR:
        template = _("%(account)s finished on %(repo)s")
    else:
        raise ValueError(f"unexpected notify-worthy envelope status {status!r}")
    return Notification.fit_subject(template.__mod__, account=account.name, repo=repo, count=count)


def _summary_text(status: str, summary: str, provider_failure: str | None) -> str:
    """An envelope's summary in the active language: a provider's failure said again, a fixed summary the classifier
    stored as its English text translated, and the model's own words as they are."""
    if status == EnvelopeStatus.FAILED and provider_failure:
        return provider_failure
    return _(summary)


def _render_payload(run, envelope) -> tuple[str, str, dict]:
    from sessions.models import RunStatus

    is_schedule = is_schedule_run(run)
    repo = run.repo_id
    name = run.session.scheduled_job.name if is_schedule else ""
    owner = str(run.session.scheduled_job.user) if is_schedule else ""
    status = envelope.status
    count = envelope.count

    # The caller gates on notifies() first, which lets an all-clear through only for a run a CI failure woke;
    # an unmatched status would leave subject unbound, so the else raises instead of guessing.
    if run.service_account is not None:
        subject = _account_subject(run.service_account, repo, status, count)
    elif is_schedule:
        if status == EnvelopeStatus.FOUND_ISSUES:
            template = _("'%(name)s' found %(count)d issue(s) on %(repo)s — %(owner)s")
        elif status == EnvelopeStatus.NEEDS_ATTENTION:
            template = _("'%(name)s' needs attention on %(repo)s — %(owner)s")
        elif status == EnvelopeStatus.NEEDS_INPUT:
            template = _("'%(name)s' is waiting for an answer on %(repo)s — %(owner)s")
        elif status == EnvelopeStatus.FAILED:
            template = _("'%(name)s' failed on %(repo)s — %(owner)s")
        elif status == EnvelopeStatus.ALL_CLEAR:
            template = _("'%(name)s' finished on %(repo)s — %(owner)s")
        else:
            raise ValueError(f"unexpected notify-worthy envelope status {status!r}")
        subject = Notification.fit_subject(template.__mod__, name=name, owner=owner, repo=repo, count=count)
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

    summary = _summary_text(status, envelope.summary, run.provider_failure_message())
    body = summary or subject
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
        "summary": summary,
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


def _render_batch_payload(run, rows: list[BatchRow]) -> tuple[str, str, dict]:
    """The rollup of ``rows``, the siblings of ``run`` its reader hears."""
    total = len(rows)
    notable = sum(notify_worthy(row.status) for row in rows)
    statuses = Counter(row.status for row in rows)
    counts = {
        "found": statuses[EnvelopeStatus.FOUND_ISSUES],
        "needs": statuses[EnvelopeStatus.NEEDS_ATTENTION],
        "needs_input": statuses[EnvelopeStatus.NEEDS_INPUT],
        "failed": statuses[EnvelopeStatus.FAILED],
        "clear": statuses[EnvelopeStatus.ALL_CLEAR],
    }
    cost = _usage_sum(row.cost_usd for row in rows)
    account = run.service_account
    is_schedule = is_schedule_run(run)
    repo_ids = sorted({r.repo for r in rows if r.repo})
    name = run.session.scheduled_job.name if is_schedule else ""
    owner = str(run.session.scheduled_job.user) if is_schedule else ""

    if is_schedule:
        template = _("'%(name)s' batch: %(notable)d/%(total)d need a look — %(owner)s")
        subject = Notification.fit_subject(template.__mod__, name=name, owner=owner, notable=notable, total=total)
    elif account is not None:
        template = _("%(account)s's batch: %(notable)d/%(total)d need a look — %(repos)s")
        subject = Notification.fit_subject(
            template.__mod__, account=account.name, repos=_summarize_repos(repo_ids), notable=notable, total=total
        )
    else:
        repo_summary = _summarize_repos(repo_ids)
        params = {"notable": notable, "total": total, "repos": repo_summary}
        # A webhook/API batch has no name or owner to identify it, so name the repos in the subject.
        if repo_summary:
            subject = _("Agent run batch: %(notable)d/%(total)d need a look — %(repos)s") % params
        else:
            subject = _("Agent run batch: %(notable)d/%(total)d need a look") % params

    if account is not None:
        body = _(
            "%(total)d of %(account)s's runs on your repositories: %(found)d found issues, %(needs_input)d waiting for "
            "input, %(needs)d need attention, %(failed)d failed, %(clear)d all-clear."
        ) % {**counts, "total": total, "account": account.name}
    else:
        body = _(
            "%(found)d found issues, %(needs_input)d waiting for input, %(needs)d need attention, %(failed)d failed, "
            "%(clear)d all-clear (of %(total)d runs)."
        ) % {**counts, "total": total}

    notable_runs, notable_runs_overflow = _notable_runs_context(rows)

    context = {
        "notable_runs": notable_runs,
        "notable_runs_overflow": notable_runs_overflow,
        "found_count": counts["found"],
        "needs_attention_count": counts["needs"],
        "needs_input_count": counts["needs_input"],
        "failed_count": counts["failed"],
        "all_clear_count": counts["clear"],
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
        "input_tokens": _usage_sum(row.input_tokens for row in rows),
        "output_tokens": _usage_sum(row.output_tokens for row in rows),
        "total_tokens": _usage_sum(row.total_tokens for row in rows),
        "cost_usd": float(cost) if cost is not None else None,
    }
    return subject, body, context


def notification_exists(recipient, source_type: str, source_id: str, event_type) -> bool:
    return Notification.objects.filter(
        recipient=recipient, source_type=source_type, source_id=source_id, event_type=event_type
    ).exists()


def deliver_to_recipients(
    recipients,
    *,
    source_type: str,
    source_id: str,
    event_type,
    render: Callable[[], tuple[str, str, dict]],
    link_url,
    channels,
    session=None,
    to_review: dict[str, str] | None = None,
    why_for: Callable[[User], str] | None = None,
) -> None:
    """Create one notification per recipient, keyed on (source_type, source_id, event_type), in the recipient's
    reader's language.

    ``render`` gives the ``(subject, body, context)`` of the event; it runs once for each language among the
    recipients, with that language active, so what it reads once for every recipient belongs outside it. Each row
    records its language, which its delivery renders the channels in.

    At-least-once-then-deduped: the unique constraint makes a repeat insert raise IntegrityError. A row
    already present under the same key is the benign dedup (raced or re-driven); its absence is a real
    bug. The existence check reuses the insert's key so the two can't diverge. One recipient's failure
    never blocks the others. A service account is never a recipient: nobody reads its notifications.

    ``session``, the one the notification is about, adds to each recipient's context the URLs of its merge requests
    (:meth:`~sessions.models.Session.merge_request_links`) on repositories that recipient can read; ``None`` leaves
    the context as given. ``to_review`` is the merge request (``{"repo_id", "url"}``) the email's main button opens,
    for a recipient who can read its repository; every other channel keeps ``link_url``. ``why_for`` gives the line each
    recipient's body ends with, in their language, which their context carries as ``why``.
    """
    merge_request_links = _session_merge_request_links(session) if session is not None else []
    by_language: defaultdict[str, list[User]] = defaultdict(list)
    for recipient in recipients:
        if getattr(recipient, "is_service_account", False):
            logger.warning(
                "Skipped a notification for %s=%s to service account pk=%s", source_type, source_id, recipient.pk
            )
            continue
        by_language[recipient.reader_language].append(recipient)
    for language, readers in by_language.items():
        with translation.override(language):
            subject, body, context = render()
            for recipient in readers:
                _notify_one(
                    recipient,
                    source_type=source_type,
                    source_id=source_id,
                    event_type=event_type,
                    subject=subject,
                    body=body,
                    link_url=link_url,
                    channels=channels,
                    context=context,
                    language=language,
                    merge_request_links=merge_request_links,
                    to_review=to_review,
                    why_for=why_for,
                )


def _notify_one(
    recipient: User,
    *,
    source_type: str,
    source_id: str,
    event_type: EventType,
    subject: str,
    body: str,
    link_url: str,
    channels: Sequence[ChannelType],
    context: dict,
    language: str,
    merge_request_links: list[dict[str, str]],
    to_review: dict[str, str] | None,
    why_for: Callable[[User], str] | None,
) -> None:
    """Create ``recipient``'s notification, ending its body with their ``why_for`` line and adding the URLs of the merge
    requests they can read to its context; a failure is logged."""
    pk = recipient.pk
    try:
        why = {"why": why_for(recipient)} if why_for is not None else {}
        notify(
            recipient=recipient,
            event_type=event_type,
            source_type=source_type,
            source_id=source_id,
            subject=subject,
            body="\n\n".join([body, *why.values()]),
            link_url=link_url,
            channels=channels,
            context={**context, **why, **_merge_requests_context(recipient, merge_request_links, to_review)},
            language=language,
        )
    except IntegrityError:
        key = f"{source_type}={source_id}"
        if notification_exists(recipient, source_type, source_id, event_type):
            logger.debug("Notification already exists for %s recipient_pk=%s (raced/re-driven)", key, pk)
        else:
            logger.exception("Unexpected IntegrityError creating notification for %s recipient pk=%s", key, pk)
    except Exception:
        logger.exception("Failed to create notification for %s=%s recipient pk=%s", source_type, source_id, pk)


def _handle_batch_completion(run, siblings, total: int) -> None:
    """Emit one rollup once every sibling in the batch is classified (has an envelope): to a service account's
    audience, each member's over the runs they hear; to anyone else, the same one over every sibling."""
    classified = siblings.filter(envelope__isnull=False).count()
    if classified < total:
        return

    rows = [BatchRow.from_values(row) for row in siblings.values(*BatchRow.COLUMNS)]
    if run.effective_muted or not any(notify_worthy(row.status) for row in rows):
        return

    account = run.service_account
    batch = AccountBatch(account, siblings) if account is not None else None
    recipients = batch.recipients() if batch is not None else resolve_recipients(run)
    if not recipients:
        logger.warning(
            "Run batch %s completed with no resolvable recipients (run_pk=%s, total=%d)", run.batch_id, run.pk, total
        )
        return

    source_type, source_id, event_type = notification_source_for_run(run, total)
    deliver = partial(
        deliver_to_recipients,
        source_type=source_type,
        source_id=source_id,
        event_type=event_type,
        link_url=f"{reverse('session_list')}?batch={run.batch_id}",
        channels=enabled_channel_types(),
    )
    if batch is None:
        deliver(recipients.values(), render=partial(_render_batch_payload, run, rows))
        return
    for pk, member in recipients.items():
        deliver([member], render=partial(_render_batch_payload, run, batch.rows(pk)), why_for=batch.why)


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

    waits_or_failed = envelope.status in (EnvelopeStatus.NEEDS_INPUT, EnvelopeStatus.FAILED)
    source_type, source_id, event_type = notification_source_for_run(run, total=1)
    account = run.service_account
    deliver_to_recipients(
        recipients.values(),
        source_type=source_type,
        source_id=source_id,
        event_type=event_type,
        render=partial(_render_payload, run, envelope),
        link_url=reverse("session_detail", kwargs={"thread_id": run.session_id}),
        channels=enabled_channel_types(),
        session=run.session,
        to_review=None if waits_or_failed else run.merge_request_to_review(),
        why_for=partial(reader_why, account, run.repo_id, fallback=is_fallback(run)) if account is not None else None,
    )
