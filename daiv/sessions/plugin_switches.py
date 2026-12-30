from __future__ import annotations

from typing import TYPE_CHECKING

from sessions.models import EventKind, EventState, InboxEvent, Session

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from mcp_connectors.selection import PluginSwitchRename


class SessionSwitches:
    """The plugin and MCP switches that sessions, and the inbox events still to run in them, hold.

    Args:
        rename: The plugin rename they follow.
    """

    FIELDS = ("plugin_overrides", "mcp_overrides")

    def __init__(self, rename: PluginSwitchRename) -> None:
        self._rename = rename

    def move(self) -> None:
        """Give each its switches under the plugin's new name. SYNC ONLY, in a transaction."""
        for thread_id in sorted(self._to_change()):
            self._move_in(thread_id)

    def _to_change(self) -> set[str]:
        """The sessions that hold a switch the rename changes, or whose events do."""
        sessions = Session.objects.exclude(plugin_overrides={}, mcp_overrides={}).order_by()
        rows = sessions.values("pk", *self.FIELDS).iterator(chunk_size=1000)
        events = self._waiting_events().values_list("session_id", "payload")
        return {row["pk"] for row in rows if self._rename.changed(row)} | {
            thread_id for thread_id, payload in events if self._rename.changed(payload)
        }

    def _move_in(self, thread_id: str) -> None:
        # The session's lock comes before its events', as in the drain.
        locked = Session.objects.select_for_update(no_key=True).filter(pk=thread_id)
        if (session := locked.values(*self.FIELDS).first()) is None:
            return
        if changed := self._rename.changed(session):
            Session.objects.filter(pk=thread_id).update(**changed)
        events = self._waiting_events().filter(session_id=thread_id).order_by("pk").select_for_update(no_key=True)
        for pk, payload in events.values_list("pk", "payload"):
            if changed := self._rename.changed(payload):
                InboxEvent.objects.filter(pk=pk).update(payload=payload | changed)

    @staticmethod
    def _waiting_events() -> QuerySet[InboxEvent]:
        """The events whose switches a run still reads. A restart puts back one that a run took."""
        return InboxEvent.objects.filter(
            kind__in=(EventKind.CHAT_MESSAGE, EventKind.MERGE_REQUEST_JOB),
            state__in=(EventState.PENDING, EventState.TAKEN),
        ).order_by()
