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

from codebase.authorization import is_catalogued, platform_account_can_write
from codebase.clients.base import PLATFORM_ERRORS, is_not_found
from codebase.utils import note_mentions_daiv
from core.constants import BOT_LABELS

if TYPE_CHECKING:
    from codebase.base import Note, User
    from codebase.clients import RepoClient
    from codebase.repo_config import RepositoryConfig

logger = logging.getLogger("daiv.webhooks")


class TriggerGate:
    """Who may trigger DAIV on one repository, read from the platform through ``client``."""

    def __init__(self, client: RepoClient, config: RepositoryConfig, repo_id: str):
        self.client = client
        self.config = config
        self.repo_id = repo_id

    def read_comment(
        self, number: int, comment_id: int, *, on_merge_request: bool, on_diff: bool = False
    ) -> Note | None:
        """Comment ``comment_id`` on issue or merge request ``number``, as the platform has it; ``None`` when the
        platform doesn't return it."""
        try:
            if on_merge_request:
                return self.client.get_merge_request_note(self.repo_id, number, comment_id, on_diff=on_diff)
            return self.client.get_issue_note(self.repo_id, number, comment_id)
        except PLATFORM_ERRORS as err:
            self._log_unreadable(err, "Could not read comment %s on %s#%s", comment_id, self.repo_id, number)
            return None

    def issue_actor(self, issue_iid: int, *, opened: bool) -> User | None:
        """Who asked for a run on an issue, as the platform records it: the author of an issue ``opened`` with a DAIV
        label, else whoever last added one. ``None`` when the platform can't say."""
        try:
            if opened:
                return self.client.get_issue(self.repo_id, issue_iid).author
            return self.client.get_issue_labeler(self.repo_id, issue_iid, BOT_LABELS)
        except PLATFORM_ERRORS as err:
            self._log_unreadable(err, "Could not read who labeled issue %s#%s", self.repo_id, issue_iid)
            return None

    def _log_unreadable(self, err: Exception, msg: str, *args: object) -> None:
        """A 404 on a repository DAIV's account reaches is what a forged or deleted event gets, so a warning. Any other
        failure drops a real trigger, and so does a 404 because the account lost the repository: the platform answers
        404 for what it can't see, even on a public repository. The access sync's catalog says which it reaches."""
        if not is_not_found(err):
            logger.error(msg, *args, exc_info=err)
        elif is_catalogued(self.repo_id):
            logger.warning(msg, *args, exc_info=err)
        else:
            logger.error(
                "%s: %s isn't among the repositories DAIV's account reaches", msg % args, self.repo_id, exc_info=err
            )

    def accepts_comment(self, note: Note | None, *, on_merge_request: bool) -> bool:
        """Whether ``note``, a comment as the platform has it, is accepted. It must exist and not be DAIV's own. On a
        merge request, one that doesn't mention DAIV is accepted from anyone, for a session that owns it to remember;
        otherwise it must mention DAIV and its author must be allowed to trigger DAIV."""
        if note is None:
            logger.info("Ignoring a comment on %s: the platform didn't return it", self.repo_id)
            return False
        bot = self.client.current_user
        if note.author.id == bot.id:
            logger.info("Ignoring a comment on %s: the platform says DAIV wrote it", self.repo_id)
            return False
        if note_mentions_daiv(note.body, bot):
            return self.allows(note.author)
        if not on_merge_request:
            logger.info("Not triggering DAIV on %s: the comment doesn't mention DAIV on the platform", self.repo_id)
        return on_merge_request

    def allows(self, actor: User | None) -> bool:
        """Whether ``actor`` may start a run on the repository; ``None``, for an account the platform couldn't name, may
        not."""
        if actor is None:
            logger.info("Not triggering DAIV on %s: the platform names no one who asked", self.repo_id)
            return False
        if not self.config.is_user_allowed(actor.username):
            logger.info("Not triggering DAIV on %s: '%s' is not in allowed_usernames", self.repo_id, actor.username)
            return False
        if self.config.allowed_usernames:
            return True
        if not platform_account_can_write(str(actor.id), self.repo_id):
            logger.info("Not triggering DAIV on %s: '%s' has no write access", self.repo_id, actor.username)
            return False
        return True
