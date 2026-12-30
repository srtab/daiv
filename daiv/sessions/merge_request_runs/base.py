import logging
import uuid
from typing import TYPE_CHECKING

from django.template.loader import render_to_string
from django.utils.translation import gettext as _

from automation.agent.hooks.replies import PromptHooksNeverStartedError
from automation.agent.provider_errors import provider_failure_of
from automation.agent.validators import AgentConfigurationError
from codebase.base import GitPlatform
from codebase.clients import RepoClient
from codebase.exceptions import CloneCredentialUnavailableError
from core.constants import PROMPT_HOOKS_NEVER_STARTED_MESSAGE
from core.site_settings import site_settings
from sessions.executor.lock import RunStoppedError, WorkerShutdownError, wait_for_slot
from sessions.inbox.merge_request_jobs import restarted_note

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

    def __init__(
        self,
        *,
        repo_id: str,
        thread_id: str,
        mention_comment_id: str | None = None,
        mention_note_id: int | None = None,
        requeue: Callable[[], Awaitable[bool]] | None = None,
    ):
        """``requeue`` enqueues the run again after a worker shutdown stopped it and says whether it goes on; ``None``
        leaves it stopped."""
        self.repo_id = repo_id
        self.thread_id = thread_id
        self.mention_comment_id = mention_comment_id
        self.mention_note_id = mention_note_id
        self.requeue = requeue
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
        context = {"asker": asker, "bot_username": self.client.current_user.username}
        with site_settings.in_instance_default():
            footer = render_to_string("core/ask_user_question.txt", context)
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
        yet", mentioning ``author`` unless it is blank; ``False`` for any other failure, which the caller reports
        itself."""
        if not isinstance(exc, _CANNOT_RUN_YET_ERRORS):
            return False
        logger.warning("%s: %s", type(self).__name__, exc)
        if self._claim_unable_note():
            with site_settings.in_instance_default():
                if author:
                    body = _("@%(author)s I can't run yet: %(reason)s") % {"author": author, "reason": exc}
                else:
                    body = _("I can't run yet: %(reason)s") % {"reason": exc}
            self._leave_comment(body, reply_to_id=self.reply_to_id)
        return True

    def _said_nothing_on_stop(self, exc: Exception) -> bool:
        """Whether someone asked the run to stop (``exc``), in which case it claims the unable note so nothing posts
        it. A worker shutdown is not that."""
        if not isinstance(exc, RunStoppedError) or isinstance(exc, WorkerShutdownError):
            return False
        self._claim_unable_note()
        return True

    async def _arequeue(self, exc: Exception) -> bool:
        """Whether ``requeue`` enqueued the run again after a worker shutdown stopped it (``exc``), claiming the unable
        note so nothing posts it. A failed requeue is logged, and the caller says the run stopped."""
        if self.requeue is None or not isinstance(exc, WorkerShutdownError):
            return False
        try:
            requeued = await self.requeue()
        except Exception:
            logger.exception("%s: could not requeue the run a worker shutdown stopped", type(self).__name__)
            return False
        if requeued:
            self._claim_unable_note()
        return requeued

    @staticmethod
    def _failure_message(exc: Exception, noun: str) -> str | None:
        """What replaces the generic first line of the unable note, in the instance default: that DAIV was restarted
        while working on this ``noun``, a key of ``RESTARTED_NOTES``, that no plugin hook could check the message, or
        the provider's failure."""
        with site_settings.in_instance_default():
            if isinstance(exc, WorkerShutdownError):
                return restarted_note(noun)
            if PromptHooksNeverStartedError.ended(exc):
                return _(PROMPT_HOOKS_NEVER_STARTED_MESSAGE)
            failure = provider_failure_of(exc)
            return failure.message() if failure else None

    def _lock_policy(self, run_id: str | None) -> LockPolicy:
        """Wait for the session's slot, which :class:`~sessions.merge_request_runs.starter.RunStarter` opened before it
        enqueued this run, under ``run_id`` so the cancel endpoint can stop it; a run without a ``Run`` row uses an id
        of its own."""
        return wait_for_slot(run_id or f"webhook-{uuid.uuid4().hex}")
