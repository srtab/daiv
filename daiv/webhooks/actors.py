"""Who may trigger DAIV through a webhook: label an issue for it, or mention it on an issue or a merge request.

A repository whose ``.daiv.yml`` lists ``allowed_usernames`` trusts exactly those accounts, whatever their role. Without
a list, the account needs write access to the repository as DAIV's repository access sync last recorded it (GitLab
Developer or above; GitHub write, maintain or admin): every such run can open or push to a merge request. A Guest, a
Reporter and an account outside the repository, a public one too, can't trigger DAIV.

The account is the one the platform names, read back from its API by the event's ids, never the payload's: whoever holds
a GitLab webhook secret can write any payload. GitHub signs its payloads, but is read the same way, so one rule covers
both platforms.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from codebase.authorization import platform_account_can_write
from codebase.clients.base import PLATFORM_ERRORS
from codebase.utils import note_mentions_daiv
from core.constants import BOT_LABELS

if TYPE_CHECKING:
    from collections.abc import Callable

    from codebase.base import Note, User
    from codebase.clients import RepoClient
    from codebase.repo_config import RepositoryConfig

logger = logging.getLogger("daiv.webhooks")


def read_comment(read: Callable[..., Note], repo_id: str, number: int, comment_id: int, **kwargs) -> Note | None:
    """The comment ``read(repo_id, number, comment_id, **kwargs)`` returns, as the platform has it; ``None`` when the
    platform doesn't return it."""
    try:
        return read(repo_id, number, comment_id, **kwargs)
    except PLATFORM_ERRORS:
        logger.warning("Could not read comment %s on %s#%s", comment_id, repo_id, number, exc_info=True)
        return None


def issue_actor(client: RepoClient, repo_id: str, issue_iid: int, *, opened: bool) -> User | None:
    """Who asked for a run on an issue, as the platform records it: the author of an issue ``opened`` with a DAIV label,
    else whoever last added one. ``None`` when the platform can't say."""
    try:
        if opened:
            return client.get_issue(repo_id, issue_iid).author
        return client.get_issue_labeler(repo_id, issue_iid, BOT_LABELS)
    except PLATFORM_ERRORS:
        logger.warning("Could not read who labeled issue %s#%s", repo_id, issue_iid, exc_info=True)
        return None


def may_comment(
    config: RepositoryConfig, repo_id: str, note: Note | None, bot: User, *, on_merge_request: bool
) -> bool:
    """Whether ``note``, a comment as the platform has it, is accepted. It must exist and not be DAIV's own. On a merge
    request, one that doesn't mention DAIV is accepted from anyone, for a session that owns it to remember; otherwise
    it must mention DAIV and its author must be allowed to trigger DAIV."""
    if note is None:
        logger.info("Ignoring a comment on %s: the platform didn't return it", repo_id)
        return False
    if note.author.id == bot.id:
        logger.info("Ignoring a comment on %s: the platform says DAIV wrote it", repo_id)
        return False
    if note_mentions_daiv(note.body, bot):
        return may_trigger(config, repo_id, note.author)
    if not on_merge_request:
        logger.info("Not triggering DAIV on %s: the comment doesn't mention DAIV on the platform", repo_id)
    return on_merge_request


def may_trigger(config: RepositoryConfig, repo_id: str, actor: User | None) -> bool:
    """Whether ``actor`` may start a run on ``repo_id``, whose configuration is ``config``; ``None``, for an account
    the platform couldn't name, may not."""
    if actor is None:
        logger.info("Not triggering DAIV on %s: the platform names no one who asked", repo_id)
        return False
    if not config.is_user_allowed(actor.username):
        logger.info("Not triggering DAIV on %s: '%s' is not in allowed_usernames", repo_id, actor.username)
        return False
    if config.allowed_usernames:
        return True
    if not platform_account_can_write(str(actor.id), repo_id):
        logger.info("Not triggering DAIV on %s: '%s' has no write access", repo_id, actor.username)
        return False
    return True
