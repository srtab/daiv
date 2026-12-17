"""The checks a run request passes before a trigger submits it.

The jobs API, MCP ``submit_job`` and ``schedule_job``, chat, the run and schedule forms and the agent's
``delegate_jobs`` take their admission checks from this module: the agent override, WRITE access on the repositories
and the named sandbox environment. Each check re-raises its failure as an :class:`AdmissionError` subclass whose
``str()`` is the user-facing message, and each trigger maps that one family to its transport (an HTTP status, an MCP
error string, a form field).
:func:`sessions.services.asubmit_batch_runs` repeats the access check at submit time through this module too, so
a denial is a :class:`RepoAccessError` wherever it is caught.

:func:`aadmit` runs the whole sequence for a batch submitted now, in this order: override, repository access,
environment, the per-repository environment of each target, then the MCP server overrides that the jobs API and MCP
``submit_job`` take. A service account's job that opens a new session first takes the account's defaults for the model
and thinking level it leaves empty (:func:`fill_account_defaults`); when that fills the model, repository access comes
first, so a repository out of reach answers not found, then an unusable default refuses the job
(:class:`UnusableDefaultModelError`) and opens the account's failure streak, then the override. A merge request job
takes them later, once it knows it opens the merge request's session
(:meth:`sessions.merge_request_runs.service.MergeRequestRuns.astart_job`), and the schedule dispatcher at each run.
Triggers that need a different sequence call the individual checks: MCP ``schedule_job`` stores the request instead of
submitting it, ``delegate_jobs`` (``sessions.delegation``) fails only the targets it is denied
and names no environment, and the run and schedule forms report each failure on its own field and take the
environment from a model choice field, not a name. Chat calls only the access and environment checks and diffs its
own MCP server selection. It validates the agent override with :mod:`automation.agent.validators` itself, because
the override that runs is the one pinned to its session and a stored override that no longer validates gets its own
message.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.utils.translation import ngettext

from asgiref.sync import sync_to_async
from mcp_connectors.selection import build_selection_pool, overrides_from_switches
from sandbox_envs.selection import aresolve_repo_envs, resolve_env_for_user

from automation.agent import validators
from codebase.authorization import REPO_ACCESS_DENIED_MESSAGE, RepositoryAccessDenied, assert_can_run, assert_catalogued
from sessions.models import Session
from sessions.signal_defs import default_model_refused

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sandbox_envs.models import SandboxEnvironment

    from accounts.models import User
    from sessions.services import RepoTarget

logger = logging.getLogger("daiv.sessions")


class AdmissionError(Exception):
    """A run request was refused; ``str(err)`` is the message to show the caller."""


class RejectedOverrideError(AdmissionError):
    """The model or thinking-level override is invalid, or no model can be resolved for the run."""


class RepoAccessError(AdmissionError):
    """The caller lacks WRITE access on ``repo_ids``. The message never names them, so a 404 stays opaque."""

    def __init__(self, repo_ids: list[str]):
        self.repo_ids = repo_ids
        super().__init__(REPO_ACCESS_DENIED_MESSAGE)

    def named(self) -> str:
        """The message naming ``repo_ids``, for a caller who chose them: it still doesn't tell which exist."""
        return ngettext(
            "Repository not found or not accessible: %(repos)s.",
            "Repositories not found or not accessible: %(repos)s.",
            len(self.repo_ids),
        ) % {"repos": ", ".join(self.repo_ids)}


class UnknownEnvironmentError(AdmissionError):
    """The named sandbox environment is not one the caller can see."""


class InvalidMcpOverridesError(AdmissionError):
    """An MCP server override names a server the caller cannot use."""


class UnusableDefaultModelError(AdmissionError):
    """A service account's new-session job names no model, and the account's default model can't be used now."""

    def __init__(self, account: User, model: str):
        self.account = account
        self.model = model
        super().__init__(
            f"{account.name}'s default model, {model}, can't be used now, and the job names no agent_model. Pass "
            f"agent_model, or ask an admin to pick another default model on {account.name}'s page."
        )


@dataclass(frozen=True)
class AccountDefaults:
    """A job's model and thinking level once its account's defaults filled what it left empty; ``default_model`` is
    the account's default model when it filled the job's, else empty."""

    user: User | None
    agent_model: str
    agent_thinking_level: str
    default_model: str = ""

    @classmethod
    def as_sent(cls, user: User | None, agent_model: str | None, agent_thinking_level: str | None) -> AccountDefaults:
        """The job's own values, filled from nothing."""
        return cls(user, (agent_model or "").strip(), (agent_thinking_level or "").strip())

    @property
    def default_unusable(self) -> bool:
        return bool(self.default_model) and not validators.is_usable_default(self.default_model)

    async def arefuse_unusable(self) -> None:
        """Refuse the job when it would run on an unusable default model: open the account's failure streak, tell
        the admins, then raise :class:`UnusableDefaultModelError`."""
        if self.user is None or not self.default_unusable:
            return
        if await sync_to_async(self.user.open_default_model_streak)():
            logger.error(
                "Service account %s (pk %s) can't run: its default model %s can't be used",
                self.user.name,
                self.user.pk,
                self.default_model,
            )
        await default_model_refused.asend_robust(sender=type(self.user), account=self.user, model=self.default_model)
        raise UnusableDefaultModelError(self.user, self.default_model)

    def accepted(self) -> None:
        """A run on the account's default model was accepted, so its failure streak, if any, ends. SYNC ONLY."""
        if self.user is not None and self.default_model:
            self.user.end_default_model_streak()

    async def aaccepted(self) -> None:
        await sync_to_async(self.accepted)()


def fill_account_defaults(
    user: User | None, agent_model: str | None, agent_thinking_level: str | None
) -> AccountDefaults:
    """The job's model and thinking level, a service account's defaults taking the place of either it leaves empty;
    a person's, or no one's, as sent. The only reader of the account's defaults."""
    sent = AccountDefaults.as_sent(user, agent_model, agent_thinking_level)
    if user is None or not user.is_service_account:
        return sent
    return AccountDefaults(
        user,
        sent.agent_model or user.default_agent_model,
        sent.agent_thinking_level or user.default_agent_thinking_level,
        default_model="" if sent.agent_model else user.default_agent_model,
    )


@dataclass(frozen=True)
class Admission:
    """A request :func:`aadmit` accepted: the normalised overrides, and each target with its environment resolved."""

    agent_model: str
    agent_thinking_level: str
    targets: list[RepoTarget]
    mcp_overrides: dict[str, str] | None


def check_agent_override(agent_model: str | None, agent_thinking_level: str | None) -> tuple[str, str]:
    """Return the normalised ``(agent_model, agent_thinking_level)``, refusing a value that names nothing usable."""
    try:
        return validators.validate_agent_override(agent_model, agent_thinking_level)
    except validators.AgentOverrideError as err:
        raise RejectedOverrideError(str(err)) from err


def check_model_available(agent_model: str, repo_ids: Iterable[str]) -> None:
    """Refuse work no model can serve: none is named, and neither the site nor each of ``repo_ids`` sets one. The
    refusal tells what a repository sets, so it comes after the access check."""
    try:
        validators.ensure_agent_model_available(agent_model, repo_ids)
    except validators.AgentOverrideError as err:
        raise RejectedOverrideError(str(err)) from err


acheck_model_available = sync_to_async(check_model_available)


def assert_repo_access(user: User, repo_ids: Iterable[str]) -> None:
    try:
        assert_can_run(user, repo_ids)
    except RepositoryAccessDenied as err:
        raise RepoAccessError(err.repo_ids) from err


aassert_repo_access = sync_to_async(assert_repo_access)


def assert_repo_catalogued(repo_ids: Iterable[str]) -> None:
    """The access check for a caller the platform already proved may run on ``repo_ids`` (a CI identity token): the
    repositories must still be ones DAIV serves."""
    try:
        assert_catalogued(repo_ids)
    except RepositoryAccessDenied as err:
        raise RepoAccessError(err.repo_ids) from err


aassert_repo_catalogued = sync_to_async(assert_repo_catalogued)


async def aresolve_environment(user: User | None, name_or_id: str | None) -> SandboxEnvironment | None:
    """The environment ``name_or_id`` names, or ``None`` when it is empty."""
    try:
        return await resolve_env_for_user(user, name_or_id)
    except LookupError as err:
        raise UnknownEnvironmentError(str(err)) from err


async def aresolve_mcp_overrides(
    user: User | None, switches: dict[str, bool] | None, thread_id: str | None = None
) -> dict[str, str] | None:
    """``switches`` applied to ``thread_id``'s MCP overrides against the caller's servers, or ``None`` when none are
    sent: a server they don't name keeps its setting."""
    if not switches:
        return None
    current = None
    if thread_id is not None:
        current = await Session.objects.filter(thread_id=thread_id).values_list("mcp_overrides", flat=True).afirst()
    try:
        pool = await sync_to_async(build_selection_pool)(user.pk if user is not None else None)
        return overrides_from_switches(switches, pool, current)
    except ValueError as err:
        raise InvalidMcpOverridesError(str(err)) from err


async def aadmit(
    *,
    user: User | None,
    repos: list[RepoTarget],
    agent_model: str | None,
    agent_thinking_level: str | None,
    environment: str | None,
    mcp_overrides: dict[str, bool] | None = None,
    thread_id: str | None = None,
    shared: bool = False,
    access_proven: bool = False,
) -> Admission:
    """Run every admission check for a batch submitted now, acting as ``user``; ``environment`` names one env for all
    of ``repos``. ``shared``: they run as one session, on its first repository's defaults.

    ``user=None`` resolves environments and MCP servers as no one's, so only global ones apply. ``access_proven``: the
    platform proved the caller may run on ``repos``, so only the catalog is checked; without it ``user`` must be
    able to run on them. A job that opens a new session, with no ``thread_id`` and no merge request, takes a service
    account's defaults for the model and thinking level it leaves empty."""
    opens_session = thread_id is None and all(target.merge_request_iid is None for target in repos)
    if opens_session:
        defaults = fill_account_defaults(user, agent_model, agent_thinking_level)
    else:
        defaults = AccountDefaults.as_sent(user, agent_model, agent_thinking_level)
    repo_ids = [target.repo_id for target in repos]
    if defaults.default_model:
        # Access first: a repository out of reach answers not found and opens no failure streak.
        await _aassert_access(user, repo_ids, access_proven=access_proven)
        await defaults.arefuse_unusable()
        model, level = check_agent_override(defaults.agent_model, defaults.agent_thinking_level)
    else:
        model, level = check_agent_override(defaults.agent_model, defaults.agent_thinking_level)
        await _aassert_access(user, repo_ids, access_proven=access_proven)
        await acheck_model_available(model, repo_ids[:1] if shared else repo_ids)
    env = await aresolve_environment(user, environment)
    targets = await aresolve_repo_envs(user=user, repos=repos, explicit_env_id=str(env.id) if env else None)
    mcp = await aresolve_mcp_overrides(user, mcp_overrides, thread_id)
    await defaults.aaccepted()
    return Admission(agent_model=model, agent_thinking_level=level, targets=targets, mcp_overrides=mcp)


async def _aassert_access(user: User | None, repo_ids: list[str], *, access_proven: bool) -> None:
    if access_proven:
        await aassert_repo_catalogued(repo_ids)
    elif user is None:
        raise RepoAccessError(repo_ids)
    else:
        await aassert_repo_access(user, repo_ids)
