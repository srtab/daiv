from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from core.constants import SANDBOX_REQUEST_MAX_BYTES


class PluginsSettings(BaseSettings):
    model_config = SettingsConfigDict(secrets_dir="/run/secrets", env_prefix="PLUGINS_", env_parse_none_str="None")

    # One request carries a plugin to the sandbox as base64, a third larger than its bytes.
    MAX_BYTES: int = Field(
        default=20 * 1024 * 1024,
        gt=0,
        le=SANDBOX_REQUEST_MAX_BYTES * 5 // 8,
        description="Maximum size, in bytes, of one plugin's unpacked files; at most 40 MiB, to fit a sandbox upload.",
    )
    MAX_FILES: int = Field(
        default=2000, gt=0, description="Maximum number of files one plugin may hold, and of parts it may declare."
    )
    FETCH_TIMEOUT_SECONDS: int = Field(
        default=120, gt=0, description="Maximum time, in seconds, that fetching one plugin or marketplace may take."
    )
    MAX_PER_PERSON: int = Field(
        default=50,
        gt=0,
        description="Maximum number of personal plugins one person may hold, and of global plugins on the site.",
    )
    REVIEW_TTL: int = Field(
        default=3600, gt=0, description="Time, in seconds, that an install review stays valid after its fetch."
    )
    REFRESH_CRON: str = Field(
        default="*/30 * * * *",
        description="Cron expression for the periodic refresh of installed plugins and of marketplaces",
    )
    MARKETPLACE_MAX_BYTES: int = Field(
        default=100 * 1024 * 1024,
        gt=0,
        description="Maximum size, in bytes, of what fetching one marketplace receives.",
    )
    MARKETPLACE_MAX_FILES: int = Field(
        default=10_000, gt=0, description="Maximum number of files one marketplace's repository may hold."
    )
    MAX_MARKETPLACES: int = Field(default=10, gt=0, description="Maximum number of marketplaces on the site.")
    HOOKS_ENABLED: bool = Field(
        default=True,
        description="Whether runs start the plugins' hooks and give agents the text of hooks that ran before.",
    )
    MAX_HOOKS: int = Field(default=50, gt=0, description="Maximum number of hooks one plugin may run.")
    SESSION_START_HOOK_TIMEOUT_SECONDS: float = Field(
        default=60, gt=0, description="Time, in seconds, a SessionStart hook without its own timeout may take."
    )
    SESSION_START_HOOK_MAX_SECONDS: float = Field(
        default=180, gt=0, le=180, description="Longest time, in seconds, any SessionStart hook may take; at most 180."
    )
    PROMPT_HOOK_MAX_SECONDS: float = Field(
        default=30, gt=0, le=30, description="Longest time, in seconds, any UserPromptSubmit hook may take; at most 30."
    )
    TOOL_HOOK_MAX_SECONDS: float = Field(
        default=25,
        gt=0,
        le=25,
        description="Longest time, in seconds, any hook around a tool call may take; at most 25.",
    )
    HOOK_TEXT_MAX_CHARACTERS: int = Field(
        default=10_000, gt=0, description="Maximum number of characters one hook may give the agent."
    )
    HOOK_EVENT_TEXT_MAX_CHARACTERS: int = Field(
        default=30_000, gt=0, description="Maximum number of characters all hooks of one event may give the agent."
    )
    HOOK_RESPONSE_MAX_CHARACTERS: int = Field(
        default=100_000,
        gt=0,
        description="Maximum number of characters of each text in a tool call's result that a PostToolUse hook gets.",
    )


settings = PluginsSettings()
