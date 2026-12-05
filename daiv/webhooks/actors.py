"""Who may trigger DAIV through a webhook: label an issue for it, or mention it on an issue or a merge request.

A repository whose ``.daiv.yml`` lists ``allowed_usernames`` trusts exactly those accounts, whatever their role. Without
a list, the account needs write access to the repository as DAIV's repository access sync last recorded it (GitLab
Developer or above; GitHub write, maintain or admin): every such run can open or push to a merge request. A Guest, a
Reporter and an account outside the repository, a public one too, can't trigger DAIV.

The account is the one the platform names, read back from its API by the event's ids, never the payload's: whoever holds
a GitLab webhook secret can write any payload.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from codebase.authorization import platform_account_can_write
from codebase.utils import note_mentions_daiv

if TYPE_CHECKING:
    from codebase.base import Note, User
    from codebase.repo_config import RepositoryConfig

logger = logging.getLogger("daiv.webhooks")


def may_mention(config: RepositoryConfig, repo_id: str, note: Note | None, bot: User) -> bool:
    """Whether ``note``, a comment as the platform has it, may start or wake a run on ``repo_id``: it exists, still
    mentions DAIV, isn't DAIV's own, and its author may trigger DAIV."""
    if note is None or note.author.id == bot.id or not note_mentions_daiv(note.body, bot):
        logger.info("Not triggering DAIV on %s: the platform has no such comment mentioning DAIV", repo_id)
        return False
    return may_trigger(config, repo_id, note.author)


def may_trigger(config: RepositoryConfig, repo_id: str, actor: User | None) -> bool:
    """Whether ``actor`` may start a run on ``repo_id``, whose configuration is ``config``; ``None``, for an account
    the platform couldn't name, may not."""
    if actor is None:
        logger.info("Not triggering DAIV on %s: the platform names no one who asked", repo_id)
        return False
    if config.lists_users:
        allowed, reason = config.is_user_allowed(actor.username), "is not in allowed_usernames"
    else:
        allowed, reason = platform_account_can_write(str(actor.id), repo_id), "has no write access"
    if not allowed:
        logger.info("Not triggering DAIV on %s: '%s' %s", repo_id, actor.username, reason)
    return allowed
