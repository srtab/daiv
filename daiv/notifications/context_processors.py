from __future__ import annotations

import logging
from typing import Any

from django.db import Error as DatabaseError
from django.utils.functional import SimpleLazyObject

from notifications.models import Notification
from notifications.needs_you import NeedsYou

logger = logging.getLogger("daiv.notifications")


def query_unread_count(user) -> int:
    """Count ``user``'s unread notifications.

    The unread count's single source of truth: the first page render reads it through
    ``unread_notification_count`` below, and every later update comes from the SSE
    endpoint (``dashboard.api.views``) recomputing it on a ``core.ui_events`` poke. Raises
    on ``DatabaseError`` so each caller picks its own degradation — a page render shows 0,
    but a live stream must keep the browser's last value rather than push a zero it cannot
    distinguish from a real one.
    """
    return Notification.objects.filter(recipient=user, read_at__isnull=True).count()


def unread_notification_count(request) -> dict[str, Any]:
    """Expose the authenticated user's unread notification and Needs-you counts to all templates.

    Provides ``unread_count`` and ``needs_you_count`` to seed the ``nav`` store in ``base_app.html``
    (so the sidebar's counts are right on first paint), and to the notifications page's tabs and Mark all as
    read. Each is wrapped in ``SimpleLazyObject`` so its queries run only if the template
    references it — non-HTML responses (redirects, HTMX fragments, SSE) skip them entirely.
    Either is 0 when it can't be read; ``NeedsYou.of_request`` logs its own failure.
    """
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {}
    user = request.user

    def _unread() -> int:
        try:
            return query_unread_count(user)
        except DatabaseError:
            logger.exception("Failed to fetch the unread notification count for user %s", user.pk)
            return 0

    def _needs_you() -> int:
        try:
            return len(NeedsYou.of_request(request))
        except DatabaseError:
            return 0

    return {"unread_count": SimpleLazyObject(_unread), "needs_you_count": SimpleLazyObject(_needs_you)}
