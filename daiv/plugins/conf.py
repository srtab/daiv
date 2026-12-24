from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class PluginsSettings(BaseSettings):
    model_config = SettingsConfigDict(secrets_dir="/run/secrets", env_prefix="PLUGINS_", env_parse_none_str="None")

    MAX_BYTES: int = Field(
        default=20 * 1024 * 1024, gt=0, description="Maximum size, in bytes, of one plugin's unpacked files."
    )
    MAX_FILES: int = Field(
        default=2000, gt=0, description="Maximum number of files one plugin may hold, and of parts it may declare."
    )
    FETCH_TIMEOUT_SECONDS: int = Field(
        default=120, gt=0, description="Maximum time, in seconds, that fetching one plugin may take."
    )
    MAX_PER_PERSON: int = Field(
        default=50,
        gt=0,
        description="Maximum number of personal plugins one person may hold, and of global plugins on the site.",
    )
    REVIEW_TTL: int = Field(
        default=3600, gt=0, description="Time, in seconds, that an install review stays valid after its fetch."
    )


settings = PluginsSettings()
