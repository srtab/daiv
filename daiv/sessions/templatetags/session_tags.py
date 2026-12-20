from decimal import Decimal
from typing import TYPE_CHECKING

from django import template
from django.contrib.humanize.templatetags.humanize import naturaltime
from django.utils import formats, timezone
from django.utils.translation import gettext, gettext_lazy

from sessions.filters import CLEARED_WITH
from sessions.models import MergeRequestOwnership

if TYPE_CHECKING:
    from collections.abc import Iterable

register = template.Library()

_CENT = Decimal("0.01")


@register.simple_tag
def session_title(session) -> str:
    """Derive a human-meaningful title for a Session."""
    if stored := (session.title or "").strip():
        return stored

    # Fall back to the thread_id prefix so there is always something to show.
    return session.thread_id[:8]


@register.filter
def duration(value):
    """Format a duration in seconds as a compact human-readable string."""
    if value is None:
        return ""
    total_seconds = int(value)
    if total_seconds < 0:
        return ""
    if total_seconds < 60:
        return gettext("%(seconds)ds") % {"seconds": total_seconds}
    minutes, seconds = divmod(total_seconds, 60)
    if minutes < 60:
        return gettext("%(minutes)dm %(seconds)ds") % {"minutes": minutes, "seconds": seconds}
    hours, minutes = divmod(minutes, 60)
    return gettext("%(hours)sh %(minutes)dm") % {"hours": formats.number_format(hours), "minutes": minutes}


@register.filter
def format_cost(value):
    """Format a Decimal cost as a compact USD string in the active language's number format."""
    if value is None:
        return ""
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    places = 4 if d < _CENT else 2
    return f"${formats.number_format(round(d, places), places)}"


@register.filter
def format_tokens(value):
    """Format token count with compact suffixes (1.2k, 45.3k, 1.2M) in the active language's number format."""
    if value is None:
        return ""
    if value >= 1_000_000:
        return f"{formats.number_format(round(value / 1_000_000, 1), 1)}M"
    if value >= 1_000:
        return f"{formats.number_format(round(value / 1_000, 1), 1)}k"
    return formats.number_format(value)


_STATUS_VARIANTS = {
    "SUCCESSFUL": "success",
    "FAILED": "failed",
    "RUNNING": "running",
    "QUEUED": "queued",
    "WAITING_INPUT": "waiting",
}


@register.filter
def status_variant(status) -> str:
    """Map RunStatus to the CSS/Alpine variant suffix used by status-badge / status-dot."""
    return _STATUS_VARIANTS.get(status, "pending")


_ORIGIN_ICONS = {
    "chat": "chat-bubble",
    "api_job": "command-line",
    "mcp_job": "cube",
    "schedule": "clock",
    "ui_job": "bolt",
    "issue_webhook": "exclamation-circle",
    "mr_webhook": "merge-request",
    "delegated_job": "agent",
    "delegation_resume": "arrow-path",
}


@register.filter
def option_label(options, value) -> str:
    """The label ``(value, label)`` pairs give ``value``, or ``value`` itself when none matches."""
    return next((label for option, label in options if option == value), value)


@register.simple_tag
def cost_text(cost, floor) -> str:
    """A cost, marked ``+`` as a floor when some of its tokens have no price, and never "$0" when none of them do."""
    if floor and not cost:
        return gettext("no price")
    return (format_cost(cost) if cost else f"${formats.number_format(0, 2)}") + ("+" if floor else "")


@register.filter
def origin_icon(origin) -> str:
    """Map a SessionOrigin value to an icon name; unknown → generic 'jobs'."""
    return _ORIGIN_ICONS.get(origin, "jobs")


def _local_days_ago(dt) -> int:
    return (timezone.localtime(timezone.now()).date() - timezone.localtime(dt).date()).days


@register.filter
def date_bucket(dt) -> str:
    """Group label for a datetime, relative to the local calendar day."""
    if dt is None:
        return gettext("Earlier")
    days = _local_days_ago(dt)
    if days <= 0:
        return gettext("Today")
    if days == 1:
        return gettext("Yesterday")
    if days <= 7:
        return gettext("Previous 7 days")
    if days <= 30:
        return gettext("Previous 30 days")
    return formats.date_format(timezone.localtime(dt), "YEAR_MONTH_FORMAT")


@register.filter
def short_timestamp(dt) -> str:
    """Relative time for today's datetimes, the local month and day for older ones."""
    if _local_days_ago(dt) <= 0:
        return naturaltime(dt)
    return formats.date_format(timezone.localtime(dt), "MONTH_DAY_FORMAT")


_DAY = 86400
# (below this many seconds or None, seconds per unit, label); the m/h/d labels are the sidebar's ``compact_time`` ones.
_AGE_UNITS = (
    (60, 60, gettext_lazy("now")),
    (3600, 60, gettext_lazy("%(count)dm")),
    (_DAY, 3600, gettext_lazy("%(count)dh")),
    (14 * _DAY, _DAY, gettext_lazy("%(count)dd")),
    (60 * _DAY, 7 * _DAY, gettext_lazy("%(count)dw")),
    (365 * _DAY, 30 * _DAY, gettext_lazy("%(count)dmo")),
    (None, 365 * _DAY, gettext_lazy("%(count)dy")),
)


@register.filter
def short_age(dt) -> str:
    """How long ago ``dt`` was, in one compact unit: ``now``, ``5m``, ``3h``, ``13d``, ``3w``, ``4mo``, ``1y``."""
    if dt is None:
        return ""
    seconds = (timezone.now() - dt).total_seconds()
    unit, label = next((unit, label) for below, unit, label in _AGE_UNITS if below is None or seconds < below)
    return label % {"count": seconds // unit}


@register.simple_tag
def age_formats() -> list[tuple[int | None, int, str]]:
    """``short_age``'s table, shared with ``sidebar-ages.js``, which rewrites the ages once a minute."""
    return [(below, unit, str(label)) for below, unit, label in _AGE_UNITS]


@register.filter
def option_param(key: str, value: str | None = None) -> dict[str, str | None]:
    """``{key: value}`` for a filter's ``{% querystring %}``, clearing the params that hang on ``key``."""
    return {key: value} | dict.fromkeys(CLEARED_WITH.get(key, ()))


_ARTIFACT_ICONS = {"markdown": "document-text", "html": "code-bracket", "image": "photo", "text": "document"}


@register.filter
def artifact_icon(kind) -> str:
    """Map an ArtifactKind value to an icon name; anything else is a generic file."""
    return _ARTIFACT_ICONS.get(kind, "paper-clip")


def linked_merge_request(session) -> dict | None:
    """The merge request a session row links, from the annotations of ``Session.objects.with_linked_merge_request``."""
    if session.linked_mr_iid is None:
        return None
    return {"iid": session.linked_mr_iid, "url": session.linked_mr_url or ""}


def attach_merge_request_states(sessions: Iterable) -> None:
    """Set each session row's ``merge_request_state``, the state of the merge request it links, in one query."""
    linked = [(session, linked_merge_request(session)) for session in sessions]
    states = MergeRequestOwnership.states_of((session.repo_id, mr["iid"]) for session, mr in linked if mr)
    for session, mr in linked:
        session.merge_request_state = mr and states[session.repo_id, mr["iid"]]


@register.simple_tag
def session_merge_request(session) -> dict | None:
    """``linked_merge_request`` with its ``state``, from ``attach_merge_request_states``."""
    merge_request = linked_merge_request(session)
    return merge_request and {**merge_request, "state": session.merge_request_state}
