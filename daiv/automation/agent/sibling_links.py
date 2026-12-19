from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.utils import translation
from django.utils.translation import gettext as _

from asgiref.sync import sync_to_async

from codebase.base import GitPlatform
from core.site_settings import site_settings

if TYPE_CHECKING:
    from collections.abc import Sequence

    from codebase.base import MergeRequest
    from codebase.clients.base import RepoClient

logger = logging.getLogger("daiv.tools")

RELATED_START = "<!-- daiv:related-merge-requests -->"
RELATED_END = "<!-- /daiv:related-merge-requests -->"

_RELATED_BLOCK = re.compile(f"{re.escape(RELATED_START)}.*?{re.escape(RELATED_END)}", re.DOTALL)


@dataclass(frozen=True)
class RelatedMergeRequest:
    client: RepoClient
    repo_slug: str
    merge_request: MergeRequest
    parent_repo_id: str = ""
    """The repository whose commit records this one, a submodule's; ``""`` for the session's own repositories."""


def _reference(entry: RelatedMergeRequest) -> str:
    separator = "!" if entry.client.git_platform == GitPlatform.GITLAB else "#"
    return f"{entry.repo_slug}{separator}{entry.merge_request.merge_request_id}"


def _headings(git_platform: GitPlatform) -> tuple[str, str, str]:
    """The headings of the merge-first, recorded-by and related groups, in the active language."""
    if git_platform == GitPlatform.GITLAB:
        return (
            _("**Merge first** (submodules this merge request points at):"),
            _("**Recorded by**:"),
            _("**Related merge requests** (same DAIV session):"),
        )
    return (
        _("**Merge first** (submodules this pull request points at):"),
        _("**Recorded by**:"),
        _("**Related pull requests** (same DAIV session):"),
    )


def render_related_block(viewer: RelatedMergeRequest, others: Sequence[RelatedMergeRequest]) -> str:
    """The block listing ``others`` on ``viewer``'s merge request as the platform's own cross-references, which it links
    and titles only for a reader who can see the referenced repository: a title written out here would reach every
    reader of this one. Submodules ``viewer`` records are listed to merge first, and the merge request that records
    ``viewer`` apart; only the groups present render, headed in the instance default."""
    merge_first = [entry for entry in others if entry.parent_repo_id and entry.parent_repo_id == viewer.repo_slug]
    recorded_by = [entry for entry in others if viewer.parent_repo_id and entry.repo_slug == viewer.parent_repo_id]
    related = [entry for entry in others if entry not in merge_first and entry not in recorded_by]
    with translation.override(site_settings.reader_language()):
        headings = _headings(viewer.client.git_platform)
    groups = list(zip(headings, (merge_first, recorded_by, related), strict=True))
    lines = [RELATED_START]
    for heading, entries in groups:
        if entries:
            if len(lines) > 1:
                lines.append("")
            lines += [heading, "", *(f"- {_reference(entry)}" for entry in entries)]
    return "\n".join([*lines, RELATED_END])


def with_related_block(description: str, block: str) -> str:
    """``description`` with its related-merge-requests block replaced by ``block``, or ``block`` appended."""
    if _RELATED_BLOCK.search(description):
        return _RELATED_BLOCK.sub(lambda _: block, description, count=1)
    if not description.strip():
        return block
    return f"{description.rstrip()}\n\n{block}"


async def aensure_related_links(entries: Sequence[RelatedMergeRequest]) -> None:
    """Make each merge request's description list the others. Best effort: failures are logged, never raised."""
    if len(entries) < 2:
        return
    for entry in entries:
        merge_request = entry.merge_request
        try:
            others = [other for other in entries if other is not entry]
            current = await sync_to_async(entry.client.get_merge_request)(
                merge_request.repo_id, merge_request.merge_request_id
            )
            current_description = current.description or ""
            description = with_related_block(current_description, render_related_block(entry, others))
            if description == current_description:
                continue
            await sync_to_async(entry.client.update_merge_request)(
                merge_request.repo_id, merge_request.merge_request_id, description=description
            )
        except Exception:
            logger.exception(
                "Could not link %s !%s to its session's other merge requests",
                entry.repo_slug,
                merge_request.merge_request_id,
            )
