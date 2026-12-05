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
    (so the badge is right on first paint), and to the notifications page's tabs and Mark all as
    read. Each is wrapped in ``SimpleLazyObject`` so its queries run only if the template
    references it — non-HTML responses (redirects, HTMX fragments, SSE) skip them entirely.
    """
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {}
    user = request.user

    def _lazy(count, what: str) -> SimpleLazyObject:
        def _count() -> int:
            try:
                return count(user)
            except DatabaseError:
                logger.exception("Failed to fetch the %s count for user %s", what, user.pk)
                return 0

        return SimpleLazyObject(_count)

    return {
        "unread_count": _lazy(query_unread_count, "unread notification"),
        "needs_you_count": _lazy(lambda user: NeedsYou(user).count(), "Needs-you"),
    }
