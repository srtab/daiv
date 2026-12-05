"""Server-rendered fallbacks for chat MR state.

The live path streams ``merge_request`` via AG-UI ``STATE_SNAPSHOT`` events; this
module seeds the page on first load and surfaces a pre-existing MR before the
agent has run. The session page's lookup is cached per repository branch for an
hour, and a merge request event on that branch clears it; the hour only bounds how
long a missed webhook leaves it stale. Each answer is stored with the branch's
generation as it was read before the lookup, and clearing bumps the generation, so a
lookup that was under way when its branch was cleared is never served.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from django.core.cache import cache

from asgiref.sync import sync_to_async

from codebase.base import MergeRequest
from codebase.clients import RepoClient
from codebase.clients.base import PLATFORM_ERRORS
from codebase.repo_config import RepositoryConfig

logger = logging.getLogger("daiv.sessions")

MERGE_REQUEST_CACHE_TIMEOUT = 60 * 60


def mr_to_payload(mr: object) -> dict[str, Any] | None:
    """Normalize a stored MergeRequest into a JSON payload for the UI.

    Accepts a live ``MergeRequest`` instance or a plain dict (re-hydrated from
    the checkpointer). Returns ``None`` for any other input.
    """
    if mr is None:
        return None
    if isinstance(mr, MergeRequest):
        data: dict[str, Any] = mr.model_dump()
    elif isinstance(mr, dict):
        data = dict(mr)
    else:
        return None
    return {
        "id": data.get("merge_request_id"),
        "url": data.get("web_url"),
        "title": data.get("title"),
        "draft": bool(data.get("draft", False)),
        "source_branch": data.get("source_branch"),
        "target_branch": data.get("target_branch"),
        "working_branch": data.get("target_branch") if data.get("from_fork") else data.get("source_branch"),
    }


async def aget_existing_mr_payload(repo_id: str, ref: str) -> dict[str, Any] | None:
    """Look up an open MR for ``ref`` on the configured git platform.

    Returns ``None`` for the default branch, missing inputs, or no open MR. A platform/transport error
    (:data:`~codebase.clients.base.PLATFORM_ERRORS`) propagates, so the caller can tell an unknown merge request
    from none.
    """
    if not repo_id or not ref:
        return None
    config = await sync_to_async(RepositoryConfig.get_config)(repo_id)
    if ref == config.default_branch:
        return None
    client = RepoClient.create_instance()
    return mr_to_payload(await sync_to_async(client.get_merge_request_by_branches)(repo_id, ref))


def _cache_key(repo_id: str, ref: str) -> str:
    return f"sessions:merge-request:{repo_id}:{ref}"


def _generation_key(repo_id: str, ref: str) -> str:
    return f"sessions:merge-request-generation:{repo_id}:{ref}"


async def aget_cached_mr_payload(repo_id: str, ref: str) -> tuple[dict[str, Any] | None, bool]:
    """:func:`aget_existing_mr_payload`, and whether the platform answered. Every answer is cached for
    :data:`MERGE_REQUEST_CACHE_TIMEOUT` seconds, shared by the sessions on the branch, a failure never."""
    key, generation_key = _cache_key(repo_id, ref), _generation_key(repo_id, ref)
    stored = await cache.aget_many([key, generation_key])
    generation = stored.get(generation_key)
    if (cached := stored.get(key)) is not None and cached.get("generation") == generation:
        return cached["merge_request"], True
    try:
        merge_request = await aget_existing_mr_payload(repo_id, ref)
    except PLATFORM_ERRORS:
        logger.exception("Failed to look up the merge request of %s on %s", repo_id, ref)
        return None, False
    await cache.aset(key, {"merge_request": merge_request, "generation": generation}, MERGE_REQUEST_CACHE_TIMEOUT)
    return merge_request, True


async def aforget_merge_request(repo_id: str, ref: str) -> None:
    """Retire the cached merge request of ``ref``, so the next page load asks the platform again."""
    # Outlives any answer stored under the old generation; once it expires, those are gone too.
    await cache.aset(_generation_key(repo_id, ref), uuid.uuid4().hex, 2 * MERGE_REQUEST_CACHE_TIMEOUT)
