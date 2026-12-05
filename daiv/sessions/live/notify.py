"""The one way to tell a session's page that something it shows has changed.

A poke bumps the session's revision and wakes the viewers of its page, which then re-read it; it carries no
state of its own. A delegated session also pokes its parent, whose page lists it. Callers pick the variant by
context: ``session_changed`` from sync code (it waits for the surrounding transaction to commit),
``asession_changed`` from async code running in autocommit. ``asidebar_changed`` tells a user's sidebar to refetch
its lists. ``needs_you=True`` also tells everyone whose Needs you can list the session to recount it, for a change that
can move it: a run there appearing, finishing or going, or the session being archived.
"""

from __future__ import annotations

import asyncio
import logging
from functools import partial

from django.db import Error, close_old_connections, transaction

from core import ui_events

logger = logging.getLogger("daiv.sessions")


def publish_session_changed(thread_id: str, *, needs_you: bool = False) -> None:
    """SYNC ONLY: poke ``thread_id``'s page, then, if that poke went out, its parent's, and with ``needs_you`` the nav
    of everyone whose Needs you can list the session: its owner and its runs' starters. Never raises."""
    from sessions.models import Run, Session

    if not ui_events.publisher.session_changed(thread_id):
        return
    try:
        row = Session.objects.filter(pk=thread_id).values_list("parent_id", "user_id").first()
        parent_id, owner_id = row or (None, None)
        people: set[int | None] = set()
        # Needs you lists top-level sessions only, so a delegated one has nobody to poke.
        if needs_you and row is not None and not parent_id:
            starters = Run.objects.filter(session_id=thread_id).order_by().values_list("user_id", flat=True).distinct()
            people = {owner_id, *starters} - {None}
    except Error:
        logger.warning(
            "live: lookup failed for thread_id=%s; its parent and people were not poked", thread_id, exc_info=True
        )
        return
    if parent_id:
        ui_events.publisher.session_changed(parent_id)
    for user_id in people:
        ui_events.publisher.notifications_changed(user_id)


def session_changed(thread_id: str | None, *, needs_you: bool = False) -> None:
    """SYNC ONLY: :func:`publish_session_changed` once the current transaction commits."""
    if not thread_id:
        return
    transaction.on_commit(partial(publish_session_changed, thread_id, needs_you=needs_you))


async def asession_changed(thread_id: str | None, *, needs_you: bool = False) -> None:
    """:func:`publish_session_changed` now; for async callers, which run in autocommit."""
    if not thread_id:
        return
    await asyncio.to_thread(_publish_in_thread, thread_id, needs_you)


async def aneeds_you_changed(user_id: int | None) -> None:
    """Poke ``user_id``'s nav to recount Needs you now; for async callers."""
    if user_id is None:
        return
    await asyncio.to_thread(ui_events.publisher.notifications_changed, user_id)


async def asidebar_changed(user_id: int | None) -> None:
    """Poke ``user_id``'s sidebar now; for async callers."""
    if user_id is None:
        return
    await asyncio.to_thread(ui_events.publisher.sidebar_changed, user_id)


def _publish_in_thread(thread_id: str, needs_you: bool) -> None:
    try:
        publish_session_changed(thread_id, needs_you=needs_you)
    finally:
        # Runs in an executor thread no request lifecycle closes, so its pooled connection would be held forever.
        close_old_connections()
