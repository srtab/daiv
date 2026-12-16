"""The links back to a run's session: those a publish puts in its commit and merge request, and the run's own URL.

Kept free of the agent stack so the run executor can build them without loading it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


@dataclass(frozen=True)
class SessionLinks:
    """Absolute URLs of the session a publish comes from: ``detail`` goes in the commit's session trailer,
    ``merge_request`` in the merge request description."""

    detail: str
    merge_request: str


type SessionLinksResolver = Callable[[], Awaitable[SessionLinks | None]]
"""Builds the run's ``SessionLinks`` when a publish has something to push; ``None`` when they can't be built."""

type RunUrlResolver = Callable[[], Awaitable[str]]
"""Builds the absolute URL of the run on its session's page, when the agent asks for it."""
