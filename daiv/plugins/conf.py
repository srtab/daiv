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


settings = PluginsSettings()
