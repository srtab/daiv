import logging
import uuid
from typing import TYPE_CHECKING

from django.template.loader import render_to_string

from automation.agent.validators import AgentConfigurationError
from codebase.base import GitPlatform
from codebase.clients import RepoClient
from codebase.exceptions import CloneCredentialUnavailableError
from core.constants import BOT_NAME
from sessions.executor.lock import stopped_by_shutdown, wait_for_slot

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sessions.executor.lock import LockPolicy
    from sessions.executor.spec import RunOutcome

logger = logging.getLogger("daiv.managers")

_CANNOT_RUN_YET_ERRORS = (AgentConfigurationError, CloneCredentialUnavailableError)


class BaseManager:
    """
    Base class for the addressor managers: each builds one agent run's ``RunSpec`` and posts its outcome back on
    the issue or merge request.
    """

    _unable_note_posted: bool = False
    """ Backing flag for :meth:`_claim_unable_note`; see that method for the rationale. """

    restart: Callable[[], Awaitable[bool]] | None = None
    """ Starts the run again after a worker shutdown stopped it, and says whether it goes on; ``None`` leaves it
    stopped. """

    _restarted: bool = False

    def __init__(
        self, *, repo_id: str, thread_id: str, mention_comment_id: str | None = None, mention_note_id: int | None = None
    ):
        self.repo_id = repo_id
        self.thread_id = thread_id
        self.mention_comment_id = mention_comment_id
        self.mention_note_id = mention_note_id
        self.client = RepoClient.create_instance()

    @property
    def reply_to_id(self) -> str | None:
        """The mention a failure comment answers under; GitHub can't reply to a comment, so only GitLab gets one."""
        return self.mention_comment_id if self.client.git_platform == GitPlatform.GITLAB else None

    def _require_mention_note_id(self) -> int:
        """The note a mention run answers; a mention task queued without one fails instead of guessing."""
        if self.mention_note_id is None:
            raise ValueError(f"The mention run on {self.repo_id} has no mention_note_id.")
        return self.mention_note_id

    @staticmethod
    def _append_footer(body: str, footer: str | None) -> str:
        if not footer:
            return body
        return f"{body.rstrip()}\n\n{footer.lstrip()}"

    def _question_comment(self, outcome: RunOutcome, *, asker: str) -> str | None:
        """The comment posting the question the run ended on, mentioning ``asker`` with how to answer it; ``None``
        without a question."""
        if outcome.agent_result["question"] is None:
            return None
        footer = render_to_string(
            "core/ask_user_question.txt", {"asker": asker, "bot_username": self.client.current_user.username}
        )
        return self._append_footer(outcome.response_text, footer.strip())

    def _claim_unable_note(self) -> bool:
        """Idempotency guard for failure comments ("unable to address" and "can't run yet").

        Two handlers can post one: the run's ``on_failure`` hook, which knows whether a draft was published, and
        the catch-all in the ``address_*`` entry point, which also covers failures before the run starts
        (fetching the mention comment). When the run itself fails, both fire, the hook first. Returns ``True``
        the first time (caller posts) and ``False`` on every later call (caller skips).
        """
        if self._unable_note_posted:
            return False
        self._unable_note_posted = True
        return True

    def _leave_comment(self, body: str, reply_to_id: str | None = None) -> None:
        raise NotImplementedError

    def _said_cannot_run_yet(self, exc: Exception, *, author: str) -> bool:
        """Answer a run refused for its configuration (no agent model, no clone credential) with "I can't run
        yet"; ``False`` for any other failure, which the caller reports itself."""
        if not isinstance(exc, _CANNOT_RUN_YET_ERRORS):
            return False
        logger.warning("%s: %s", type(self).__name__, exc)
        if self._claim_unable_note():
            self._leave_comment(f"@{author} I can't run yet: {exc}", reply_to_id=self.reply_to_id)
        return True

    async def _arestart(self, exc: Exception) -> bool:
        """Whether the run ``exc`` stopped goes on: a worker shutdown stopped it and :attr:`restart` started it again.
        A failed restart is logged, and the caller says the run stopped."""
        if self.restart is None or not stopped_by_shutdown(exc):
            return False
        try:
            self._restarted = await self.restart()
        except Exception:
            logger.exception("%s: could not restart the run a worker shutdown stopped", type(self).__name__)
        return self._restarted

    @staticmethod
    def _restarted_note(noun: str) -> str:
        """The first line of the unable note for a run a worker shutdown stopped and nothing started again."""
        return f"{BOT_NAME} was restarted while working on this {noun}, so it stopped before it finished."

    def _lock_policy(self) -> LockPolicy:
        """Wait for the session's slot, which :class:`~sessions.merge_request_runs.starter.RunStarter` opened before it
        enqueued this run."""
        return wait_for_slot(f"webhook-{uuid.uuid4().hex}")
