from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum

from plugins.hooks import SESSION_START

from automation.agent.constants import REPO_PATH


class SessionSource(StrEnum):
    """Why the hooks of ``SessionStart`` run."""

    STARTUP = "startup"
    CLEAR = "clear"
    COMPACT = "compact"


@dataclass(frozen=True)
class SessionStart:
    """The start of a session, or of what follows a ``/clear`` or a compaction.

    Args:
        source: Which of these it is.
        thread_id: The session's thread.
    """

    source: SessionSource
    thread_id: str

    name = SESSION_START

    @property
    def matched(self) -> str:
        """What a hook's matcher is compared with."""
        return self.source.value

    def as_json(self) -> bytes:
        """The hook's stdin, in Claude Code's fields. It names no person."""
        return json.dumps({
            "session_id": self.thread_id,
            "transcript_path": "",
            "cwd": REPO_PATH,
            "permission_mode": "default",
            "hook_event_name": self.name,
            "source": self.source.value,
        }).encode()
