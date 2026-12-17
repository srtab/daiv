"""The model and thinking level a run gets while nobody picks one, as the agent picker names them."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from automation.agent.agent_settings import resolve_agent_default
from automation.agent.model_spec import canonical_model_spec
from automation.agent.validators import AgentOverrideError, is_usable_default, validate_agent_override
from codebase.repo_config import RepositoryConfig
from core.site_settings import site_settings

if TYPE_CHECKING:
    from accounts.models import User

logger = logging.getLogger("daiv.automation")

type DefaultSource = Literal["repository", "site", "account", "each", "use", ""]


@dataclass(frozen=True)
class AgentDefault:
    """``source`` says who sets the model, empty when no one does: ``each`` stands for repositories whose defaults can
    differ, ``use`` for a setting left unset. ``thinking_level`` stands on its own: it runs with a picked model too.
    ``usable`` is ``False`` when the repository or the account names a model no run can use now; a site model on a
    disabled provider counts as none."""

    source: DefaultSource
    model: str
    thinking_level: str
    usable: bool = True

    @classmethod
    def for_site(cls) -> AgentDefault:
        return cls._resolve(RepositoryConfig())

    @classmethod
    def for_repository(cls, repo_id: str) -> AgentDefault:
        """Reads the repository's ``.daiv.yml`` when it isn't cached, and raises what the git platform's client does."""
        return cls._resolve(RepositoryConfig.get_config(repo_id))

    @classmethod
    def for_account(cls, account: User) -> AgentDefault:
        """What a service account sets for itself, ahead of any repository's: a model, a level, both or neither."""
        model = canonical_model_spec(account.default_agent_model)
        return cls(
            "account" if model else "",
            model,
            account.default_agent_thinking_level,
            usable=not model or is_usable_default(model),
        )

    @classmethod
    def _resolve(cls, repo: RepositoryConfig) -> AgentDefault:
        model, level = resolve_agent_default(site=site_settings.snapshot(), repo=repo)
        model = canonical_model_spec(model)
        thinking_level = level or ""
        if not model:
            return cls("", "", thinking_level)
        if repo.models.agent.model:
            return cls("repository", model, thinking_level, usable=is_usable_default(model))
        try:
            validate_agent_override(model, None)
        except AgentOverrideError as err:
            logger.warning("The site's default model %r can't be used, so the picker offers none: %s", model, err)
            return cls("", "", thinking_level)
        return cls("site", model, thinking_level)
