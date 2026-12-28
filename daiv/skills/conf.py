from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class SkillsSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DAIV_AGENT_", env_parse_none_str="None")

    CUSTOM_SKILLS_PATH: Path | None = Field(
        default=Path.home() / "data" / "skills",
        description="Path to the folder of skills an operator mounts for every repository. Set to None to disable.",
    )


settings = SkillsSettings()
