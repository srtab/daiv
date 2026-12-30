"""What each event says, written once for every chat channel.

Each definition turns ``Notification.context`` into ordered :class:`Row` s; a channel's formatter
decides how a row looks. ``EVENT_ROWS`` is the one event → definition registry.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from notifications.channels.renderers.base import (
    Row,
    breakdown_value,
    fmt_duration,
    merge_request_rows,
    repo_list,
    usage_rows,
)
from notifications.choices import EventType

if TYPE_CHECKING:
    from collections.abc import Callable

    from notifications.models import Notification


def _job_finished(ctx: dict) -> list[Row]:
    return [
        Row(_("Trigger"), ctx.get("trigger_label") or "—"),
        Row(_("Duration"), fmt_duration(ctx.get("duration_seconds"))),
        *usage_rows(ctx),
    ]


def _schedule_finished(ctx: dict) -> list[Row]:
    return [
        Row(_("Repository"), ctx.get("repo_id") or "—"),
        Row(_("Owner"), ctx.get("trigger_owner") or "—"),
        Row(_("Duration"), fmt_duration(ctx.get("duration_seconds"))),
        *usage_rows(ctx),
    ]


def _job_batch_finished(ctx: dict) -> list[Row]:
    results = _("⚑ {notable} · ✓ {clear} of {total}").format(
        notable=ctx.get("notable_count", 0), clear=ctx.get("all_clear_count", 0), total=ctx.get("total", 0)
    )
    rows = [
        Row(_("Results"), results),
        Row(_("Breakdown"), breakdown_value(ctx)),
        Row(_("Duration"), fmt_duration(ctx.get("duration_seconds"))),
    ]
    if owner := ctx.get("trigger_owner"):
        rows.append(Row(_("Owner"), owner))
    rows += usage_rows(ctx, cost_label=_("Total cost"))
    if repo_ids := ctx.get("repo_ids"):
        rows.append(Row(_("Repositories"), repo_list(repo_ids), wide=True))
    return rows


def _pipeline_watch_exhausted(ctx: dict) -> list[Row]:
    rows = [Row(_("Repository"), ctx.get("repo_id") or "—")]
    if iid := ctx.get("merge_request_iid"):
        rows.append(Row(ngettext("Merge request", "Merge requests", 1), f"!{iid}"))
    rows.append(Row(_("Attempts"), str(ctx.get("attempts") or "—")))
    if jobs := ctx.get("failing_jobs"):
        rows.append(Row(_("Failing jobs"), ", ".join(jobs), wide=True))
    if pipeline_url := ctx.get("pipeline_url"):
        # Already absolute (a CI host URL), so it must not go through link_of().
        rows.append(Row(_("Pipeline"), pipeline_url, wide=True, whole_lines=True))
    return rows


def _schedule_dispatch_failed(ctx: dict) -> list[Row]:
    repo_ids = ctx.get("repo_ids") or []
    return [
        Row(_("Repositories") if len(repo_ids) > 1 else _("Repository"), repo_list(repo_ids) or "—"),
        Row(_("Last run"), ctx.get("last_run") or "—"),
        Row(_("Reason"), ctx.get("reason") or "—", wide=True),
    ]


def _inbox_paused(ctx: dict) -> list[Row]:
    return [
        Row(_("Repository"), ctx.get("repo_id") or "—"),
        Row(_("Session"), ctx.get("session_title") or "—"),
        Row(_("Runs in a row"), str(ctx.get("runs_in_a_row") or "—")),
    ]


def _service_account_model_refused(ctx: dict) -> list[Row]:
    return [Row(_("Account"), ctx.get("account") or "—"), Row(_("Default model"), ctx.get("model") or "—", wide=True)]


def _service_account_key_expiring(ctx: dict) -> list[Row]:
    return [*_key_rows(ctx), Row(_("Expires"), ctx.get("date") or "—")]


def _service_account_key_expired(ctx: dict) -> list[Row]:
    return [*_key_rows(ctx), Row(_("Expired"), ctx.get("date") or "—")]


def _key_rows(ctx: dict) -> list[Row]:
    return [Row(_("Account"), ctx.get("account") or "—"), Row(_("API key"), ctx.get("key") or "—")]


def _plugin_hooks_changed(ctx: dict) -> list[Row]:
    hooks = ctx.get("hooks") or []
    return [
        Row(_("Plugin"), ctx.get("plugin") or "—"),
        Row(_("Hooks"), "\n".join(f"{hook['event']}: {hook['command']}" for hook in hooks), wide=True, code=True),
    ]


def _plugin_message_blocked(ctx: dict) -> list[Row]:
    return [
        Row(_("Plugin"), ctx.get("plugin") or "—"),
        Row(_("Repository"), ctx.get("repo_id") or "—"),
        Row(_("Trigger"), ctx.get("trigger") or "—"),
    ]


EVENT_ROWS: dict[str, Callable[[dict], list[Row]]] = {
    EventType.JOB_FINISHED: _job_finished,
    EventType.SCHEDULE_FINISHED: _schedule_finished,
    EventType.JOB_BATCH_FINISHED: _job_batch_finished,
    EventType.PIPELINE_WATCH_EXHAUSTED: _pipeline_watch_exhausted,
    EventType.SCHEDULE_DISPATCH_FAILED: _schedule_dispatch_failed,
    EventType.INBOX_PAUSED: _inbox_paused,
    EventType.SERVICE_ACCOUNT_MODEL_REFUSED: _service_account_model_refused,
    EventType.SERVICE_ACCOUNT_KEY_EXPIRING: _service_account_key_expiring,
    EventType.SERVICE_ACCOUNT_KEY_EXPIRED: _service_account_key_expired,
    EventType.PLUGIN_HOOKS_CHANGED: _plugin_hooks_changed,
    EventType.PLUGIN_MESSAGE_BLOCKED: _plugin_message_blocked,
}


def event_rows(notification: Notification) -> list[Row] | None:
    """The notification's rows, then the session's merge requests when its context carries them, then why the reader
    got it when the context says, or ``None`` for an event with no definition yet (channels send plain text)."""
    build = EVENT_ROWS.get(notification.event_type)
    if build is None:
        return None
    rows = [*build(notification.context), *merge_request_rows(notification.context)]
    if why := notification.context.get("why"):
        rows.append(Row(_("Why"), why, wide=True))
    return rows
