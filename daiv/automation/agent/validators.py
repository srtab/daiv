from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.utils.translation import gettext

from automation.agent.model_spec import parse_model_spec
from codebase.repo_config import RepositoryConfig
from core.models import ThinkingLevelChoices
from core.site_settings import site_settings

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger("daiv.automation")


class AgentOverrideError(ValueError):
    """Raised when the user-supplied agent override is invalid.

    Carries the same message text across API/MCP/form surfaces so callers can
    surface it verbatim without per-layer rephrasing.
    """


class AgentConfigurationError(RuntimeError):
    """Raised when no agent model can be resolved for a run.

    Fires from :func:`automation.agent.agent_settings.resolve_agent_settings` when the
    run's agent chain resolves to no model. Surfaces from MCP / API / webhook layers so
    an admin can see why a run was refused.
    """


_VALID_LEVELS = frozenset(ThinkingLevelChoices.values)


def validate_agent_override(agent_model: str | None, agent_thinking_level: str | None) -> tuple[str, str]:
    """Validate the per-run model override pair.

    Returns the normalised ``(agent_model, agent_thinking_level)`` strings: empty
    string when the input is ``None`` or empty. ``agent_model`` is parsed against
    the live ``Provider`` table and rejected when its provider row is disabled —
    catching the case at submit time rather than blowing up inside
    :func:`automation.agent.base.get_model_kwargs` mid-run.
    ``agent_thinking_level`` is checked against ``ThinkingLevelChoices``. Either
    field may be empty independently — setting thinking without a model overrides
    effort on the auto-resolved model.
    """
    model = (agent_model or "").strip()
    level = (agent_thinking_level or "").strip()

    if model:
        try:
            resolved = parse_model_spec(model)
        except ValueError as err:
            raise AgentOverrideError(str(err)) from err
        if not resolved.row.is_enabled:
            raise AgentOverrideError(
                gettext("Provider '%(slug)s' is disabled. Enable it or pick a model from another provider.")
                % {"slug": resolved.row.slug}
            )

    if level and level not in _VALID_LEVELS:
        raise AgentOverrideError(
            gettext("Invalid thinking level '%(level)s'. Valid: %(levels)s.")
            % {"level": level, "levels": ", ".join(sorted(_VALID_LEVELS))}
        )

    return model, level


def is_usable_default(agent_model: str) -> bool:
    """Whether a default model, whoever sets it, can serve a run now: it passes the check a job's own
    ``agent_model`` passes, and its provider has an API key. Provider runtime faults are not judged here."""
    try:
        model, _level = validate_agent_override(agent_model, None)
    except AgentOverrideError:
        return False
    return bool(model) and parse_model_spec(model).row.api_key is not None


def ensure_agent_model_available(agent_model: str, repo_ids: Iterable[str]) -> None:
    """Submit-time check: refuse to enqueue work when no model can be resolved.

    The override layer (:func:`validate_agent_override`) only validates that a
    *provided* value is well-formed. This helper enforces that a model is *available*
    at all — i.e. the caller supplied one, the admin configured a system default, OR each of ``repo_ids``, the
    repositories whose defaults the work runs on, sets one in its ``.daiv.yml``. The refusal names those that don't,
    so check the caller's access to them first. Raising at submit time gives MCP / API callers
    a clear 4xx-style refusal instead of a deferred failure inside the async agent kickoff.

    SYNC ONLY: reading a ``.daiv.yml`` that isn't cached calls the git platform.
    """
    if agent_model or site_settings.agent_model_name:
        return
    repo_ids = list(repo_ids)
    unset = [repo_id for repo_id in repo_ids if not _may_set_agent_model(repo_id)]
    if unset:
        raise AgentOverrideError(
            gettext(
                "No agent model specified and no system default is configured, and these repositories set none in "
                ".daiv.yml: %(repos)s. Pass `agent_model` explicitly, or ask an administrator to set the system "
                "default."
            )
            % {"repos": ", ".join(unset)}
        )
    if not repo_ids:
        raise AgentOverrideError(
            gettext(
                "No agent model specified and no system default is configured. Pass `agent_model` explicitly, or ask "
                "an administrator to set the system default."
            )
        )


def _may_set_agent_model(repo_id: str) -> bool:
    """Whether ``repo_id``'s ``.daiv.yml`` sets a model. ``True`` too when it can't be read: the run reads it again
    and fails with the reason if it must."""
    try:
        return bool(RepositoryConfig.get_config(repo_id).models.agent.model)
    except Exception:
        logger.exception("Couldn't read the agent model of repository %s; leaving it to the run", repo_id)
        return True
