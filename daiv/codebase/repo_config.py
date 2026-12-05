from __future__ import annotations

import logging
from io import StringIO
from typing import TYPE_CHECKING, Annotated, Any

from django.core.cache import cache

import yaml
from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    Field,
    PrivateAttr,
    SkipValidation,
    ValidationError,
    field_validator,
)

from core.constants import BEFORE_PUBLISH_MAX_COMMANDS, ModelName  # noqa: TC001
from core.model_choice import ModelChoice, parse_model_choices  # noqa: TC001
from core.models import ThinkingLevelChoices as ThinkingLevel  # noqa: TC001

if TYPE_CHECKING:
    from codebase.base import Repository
    from codebase.clients import RepoClient

CONFIGURATION_FILE_NAME = ".daiv.yml"
CONFIGURATION_CACHE_KEY_PREFIX = "repo_config:v2:"
CONFIGURATION_CACHE_TIMEOUT = 60 * 60 * 1  # 1 hour
UNREADABLE_CONFIGURATION_CACHE_TIMEOUT = 60 * 5
_ALLOWLIST_UNREADABLE_CACHE_KEY = "_allowlist_unreadable"


logger = logging.getLogger("daiv.core")


class IssueAddressing(BaseModel):
    """
    Issue addressing configuration.
    """

    enabled: bool = Field(default=True, description="Enable issue addressing features.")


class PullRequestAssistant(BaseModel):
    """
    Pull request assistant configuration.
    """

    enabled: bool = Field(default=True, description="Enable pull request assistant features.")
    review_status: bool = Field(
        default=True,
        description=(
            "Show running code reviews as a commit status (GitLab) or check run (GitHub) on the reviewed commit, "
            "and on GitLab as a reaction on the merge request."
        ),
    )


class PipelineWatch(BaseModel):
    """
    CI babysitting configuration.
    """

    enabled: bool = Field(
        default=True, description="Watch CI on merge requests DAIV publishes and try to fix failures."
    )
    max_attempts: int | None = Field(
        default=None, description="How many fix attempts to spend on one merge request before handing back."
    )


class Hooks(BaseModel):
    """
    Commands DAIV runs at fixed points of a run.
    """

    before_publish: tuple[str, ...] | None = Field(
        default=None,
        max_length=BEFORE_PUBLISH_MAX_COMMANDS,
        description=(
            f"Commands DAIV runs before publishing a run's changes, at most {BEFORE_PUBLISH_MAX_COMMANDS}. Each must "
            "exit 0. An empty list turns verification off for the repository."
        ),
    )

    @field_validator("before_publish")
    @classmethod
    def _strip_commands(cls, commands: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if commands is None:
            return None
        stripped = tuple(command.strip() for command in commands)
        if not all(stripped):
            raise ValueError("before_publish commands must not be blank")
        return stripped


class SlashCommands(BaseModel):
    """
    Slash commands configuration.
    """

    enabled: bool = Field(default=True, description="Enable slash command features.")


class Memory(BaseModel):
    """
    Learned repository memory configuration.
    """

    enabled: bool = Field(
        default=True,
        description=(
            "Enable learned repository memory: observation capture from finished runs, "
            "periodic consolidation, and system prompt injection."
        ),
    )


class Checkout(BaseModel):
    """
    What DAIV checks out beyond the repository's own files.
    """

    submodules: bool = Field(
        default=False,
        description=(
            "Check out the repository's submodules, nested ones included, at the commits the branch records, and "
            "publish changes inside those the person can write as merge requests in their own repositories."
        ),
    )
    lfs: bool = Field(
        default=False,
        description=(
            "Download the content of LFS-tracked files, in the repository and in the submodules DAIV checked out, up "
            "to the operator's limit. Changes to LFS-tracked files are not published."
        ),
    )


class Orchestration(BaseModel):
    """
    Delegation configuration.
    """

    enabled: bool = Field(
        default=True,
        description=(
            "Let the agent delegate tailored sub-jobs, to other repositories or to new sessions on this one, with the "
            "delegate_jobs tool and resume once they finish."
        ),
    )


class AgentModelConfig(BaseModel):
    """
    Model configuration for the DAIV agent.
    """

    model: ModelName | str | None = Field(
        default=None, description=("Model name for DAIV tasks. Overrides DAIV_AGENT_MODEL_NAME environment variable.")
    )
    fallback_model: ModelName | str | None = Field(
        default=None,
        description=(
            "Fallback model name for DAIV tasks. Overrides DAIV_AGENT_FALLBACK_MODEL_NAME environment variable."
        ),
    )
    thinking_level: ThinkingLevel | None = Field(
        default=None,
        description=("Thinking level for DAIV tasks. Overrides DAIV_AGENT_THINKING_LEVEL environment variable."),
    )


class DiffToMetadataModelConfig(BaseModel):
    """
    Model configuration for the diff to metadata agent.
    """

    model: ModelName | str | None = Field(
        default=None,
        description=(
            "Model name to transform a diff into metadata for a pull request/commit message. "
            "Overrides DAIV_DIFF_TO_METADATA_MODEL_NAME environment variable."
        ),
    )
    fallback_model: ModelName | str | None = Field(
        default=None,
        description=(
            "Fallback model name for diff to metadata. "
            "Overrides DAIV_DIFF_TO_METADATA_FALLBACK_MODEL_NAME environment variable."
        ),
    )


def _model_choice_entries(value: Any) -> dict[str, ModelChoice]:
    return parse_model_choices(value, source=CONFIGURATION_FILE_NAME)


ModelChoiceMap = Annotated[dict[str, SkipValidation[ModelChoice]], BeforeValidator(_model_choice_entries)]


class Models(BaseModel):
    """
    Model configuration for all agents.
    """

    agent: AgentModelConfig = Field(default_factory=AgentModelConfig, description="Configuration for the DAIV agent.")
    diff_to_metadata: DiffToMetadataModelConfig = Field(
        default_factory=DiffToMetadataModelConfig, description="Configuration for the diff to metadata agent."
    )
    skills: ModelChoiceMap = Field(
        default_factory=dict,
        description=(
            "Model spec, or {model, thinking_level}, per skill name, overriding the site configuration's entry. "
            "A null or empty value leaves the site's entry in place. Checked when a run uses it, not on load."
        ),
    )
    subagents: ModelChoiceMap = Field(
        default_factory=dict,
        description=(
            "Model spec, or {model, thinking_level}, per subagent name, overriding the site configuration's entry. "
            "A null or empty value leaves the site's entry in place. Checked when a run uses it, not on load."
        ),
    )


class RepositoryConfig(BaseModel):
    """
    Configuration for a repository.
    """

    allowed_usernames: tuple[Annotated[str, Field(coerce_numbers_to_str=True)], ...] = Field(
        default_factory=tuple,
        description=(
            "List of usernames allowed to interact with DAIV on this repository. "
            "When empty, all users are allowed. "
            "Useful for public repositories where you want to restrict who can trigger DAIV."
        ),
    )

    default_branch: str | None = Field(
        default=None,
        description=(
            "Specifies the default branch DAIV should use. If not set, the repository default branch will be used."
        ),
    )
    context_file_name: str | None = Field(
        default="AGENTS.md", description="File name to load from the repository in the format of https://agents.md/."
    )
    suggest_context_file: bool = Field(
        default=True,
        description=(
            "Suggest creating a context file (e.g. AGENTS.md) when DAIV opens a merge request and the file is missing."
        ),
    )
    session_link: bool = Field(
        default=True,
        description=(
            "Link back to the DAIV sessions that produced the changes, from the descriptions of merge requests "
            "DAIV opens and from a DAIV-Session trailer on every commit."
        ),
    )

    # Codebase restrictions
    omit_content_patterns: tuple[str, ...] = Field(
        default=("*package-lock.json", "*pnpm-lock.yaml", "*.lock", "*.svg"),
        description=(
            "List of path patterns that DAIV can see they exist in the repository but not their content. "
            "This is useful to avoid indexing large files that are not relevant to the codebase or that are generated. "
            "For example, large images, videos, or other media files, lock files, etc..."
            "For more information on the patterns syntax, refer to the `fnmatch` documentation: "
            "https://docs.python.org/3/library/fnmatch.html"
        ),
    )

    # Features
    slash_commands: SlashCommands = Field(
        default_factory=SlashCommands, description="Configure slash command features."
    )
    pull_request_assistant: PullRequestAssistant = Field(
        default_factory=PullRequestAssistant,
        validation_alias=AliasChoices("pull_request_assistant", "code_review"),
        description="Configure pull request assistant features.",
    )
    issue_addressing: IssueAddressing = Field(
        default_factory=IssueAddressing, description="Configure issue addressing features."
    )
    pipeline_watch: PipelineWatch = Field(
        default_factory=PipelineWatch, description="Configure CI babysitting for published merge requests."
    )
    hooks: Hooks = Field(default_factory=Hooks, description="Configure commands DAIV runs at fixed points of a run.")
    memory: Memory = Field(default_factory=Memory, description="Configure learned repository memory features.")
    checkout: Checkout = Field(
        default_factory=Checkout, description="Configure checking out submodules and Git LFS content."
    )
    orchestration: Orchestration = Field(
        default_factory=Orchestration,
        description="Configure delegation of sub-jobs to other repositories or to this one.",
    )
    models: Models = Field(default_factory=Models, description="Configure model settings for agents.")

    _allowlist_unreadable: bool = PrivateAttr(default=False)

    def is_user_allowed(self, username: str) -> bool:
        """
        Check if a user is allowed to interact with DAIV on this repository.
        When the allowlist is empty, all users are allowed; when the file or its allowlist could not be parsed, none.
        """
        if self._allowlist_unreadable:
            return False
        if not self.allowed_usernames:
            return True
        return username.lower() in {u.lower() for u in self.allowed_usernames}

    @classmethod
    def _read(cls, repo_id: str, repository: Repository, repo_client: RepoClient) -> RepositoryConfig:
        """The configuration in the repository's file on its default branch, the defaults when there is none."""
        try:
            content = repo_client.get_repository_file(repo_id, CONFIGURATION_FILE_NAME, ref=repository.default_branch)
        except UnicodeDecodeError:
            logger.exception("%s for repository %s is not UTF-8; allowing no one", CONFIGURATION_FILE_NAME, repo_id)
            return cls._unreadable()
        return cls._from_file(repo_id, content) if content else cls()

    @classmethod
    def _from_file(cls, repo_id: str, content: str) -> RepositoryConfig:
        """Parse ``content``, the repository's configuration file. A value that doesn't validate drops the rest of the
        file to the defaults but keeps ``allowed_usernames``; a file or allowlist that can't be parsed allows no one."""
        try:
            data = yaml.safe_load(StringIO(content))
        except yaml.YAMLError:
            logger.exception("Failed to parse %s for repository %s; allowing no one", CONFIGURATION_FILE_NAME, repo_id)
            return cls._unreadable()
        if data is None:
            return cls()
        if not isinstance(data, dict):
            logger.error("%s for repository %s is not a mapping; allowing no one", CONFIGURATION_FILE_NAME, repo_id)
            return cls._unreadable()
        try:
            return cls.model_validate(data)
        except ValidationError:
            logger.exception(
                "Failed to parse %s for repository %s; using the defaults for all but allowed_usernames",
                CONFIGURATION_FILE_NAME,
                repo_id,
            )
        if "allowed_usernames" not in data:
            return cls()
        try:
            return cls.model_validate({"allowed_usernames": data["allowed_usernames"]})
        except ValidationError:
            logger.error(
                "Failed to parse allowed_usernames in %s for repository %s; allowing no one",
                CONFIGURATION_FILE_NAME,
                repo_id,
            )
            return cls._unreadable()

    @classmethod
    def _unreadable(cls) -> RepositoryConfig:
        config = cls()
        config._allowlist_unreadable = True
        return config

    @classmethod
    def _from_cache(cls, cached: dict[str, Any]) -> RepositoryConfig:
        config = cls(**cached)
        config._allowlist_unreadable = cached.get(_ALLOWLIST_UNREADABLE_CACHE_KEY, False)
        return config

    @staticmethod
    def get_config(
        repo_id: str,
        *,
        repository: Repository | None = None,
        offline: bool = False,
        repo_client: RepoClient | None = None,
    ) -> RepositoryConfig:
        """
        Get the configuration for a repository.
        If the configuration file is not found, a default configuration is returned.
        The configuration is cached for a period of time to avoid unnecessary requests to the repository.

        Args:
            repo_id (str): The repository ID.
            repository (Repository | None): The repository object.
            offline (bool): The cached configuration, else the defaults uncached; never reads the file.
            repo_client (RepoClient | None): The client to read the repository with; the configured platform's when
                omitted.

        Returns:
            RepositoryConfig: The configuration for the repository.
        """
        from codebase.clients import RepoClient

        cache_key = f"{CONFIGURATION_CACHE_KEY_PREFIX}{repo_id}"

        if (cached_config := cache.get(cache_key)) is not None:
            return RepositoryConfig._from_cache(cached_config)

        if repo_client is None:
            repo_client = RepoClient.create_instance()

        if repository is None:
            repository = repo_client.get_repository(repo_id)

        if offline:
            return RepositoryConfig(default_branch=repository.default_branch)

        config = RepositoryConfig._read(repo_id, repository, repo_client)
        if not config.default_branch:
            config.default_branch = repository.default_branch

        cached = config.model_dump(exclude_unset=True)
        timeout = CONFIGURATION_CACHE_TIMEOUT
        if config._allowlist_unreadable:
            cached[_ALLOWLIST_UNREADABLE_CACHE_KEY] = True
            timeout = UNREADABLE_CONFIGURATION_CACHE_TIMEOUT
        cache.set(cache_key, cached, timeout)
        logger.info("Cached configuration for repository %s", repo_id)
        return config

    @staticmethod
    def invalidate_cache(repo_id: str) -> None:
        """
        Invalidate cache for a specific repository.
        """
        cache.delete(f"{CONFIGURATION_CACHE_KEY_PREFIX}{repo_id}")
        logger.info("Invalidated cache for repository %s", repo_id)
