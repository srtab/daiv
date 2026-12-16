"""The links back to a run's session: for the agent to give when asked, and for a publish's commit and merge request.

Kept free of the agent stack so the run executor can build them without loading it.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SessionLinks:
    """Absolute URLs of a run's session: ``detail`` goes in the agent's system prompt and the commit's session trailer,
    ``merge_request`` in the merge request description."""

    detail: str
    merge_request: str
