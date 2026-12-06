from typing import Literal

from pydantic import Field, HttpUrl, IPvAnyNetwork, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class CoreSettings(BaseSettings):
    model_config = SettingsConfigDict(secrets_dir="/run/secrets", env_prefix="DAIV_", env_parse_none_str="None")

    ENCRYPTION_KEY: SecretStr | None = Field(
        default=None,
        description=(
            "Key for encrypting secrets stored in the database: a raw Fernet key or any passphrase. "
            "If not set, the keys are derived from DJANGO_SECRET_KEY via HKDF."
        ),
    )
    ENCRYPTION_ALGORITHM: Literal["aes256gcm", "fernet"] = Field(
        default="aes256gcm",
        description=(
            "Algorithm for newly stored secrets. Values stored with either algorithm stay readable; "
            "'fernet' is for rolling back to a DAIV version that can't read AES-256-GCM values."
        ),
    )

    EXTERNAL_URL: HttpUrl = Field(default=HttpUrl("https://127.0.0.1:8000"), description="URL of the DAIV webapp")
    JOBS_CI_IDENTITY_AUDIENCE: str | None = Field(
        default=None,
        description=(
            "The audience (`aud`) a CI identity token must carry to submit jobs. Defaults to DAIV_EXTERNAL_URL."
        ),
    )

    ALLOWED_INTERNAL_NETWORKS: tuple[IPvAnyNetwork, ...] = Field(
        default=(),
        description=(
            "Internal networks that web_fetch and personal MCP servers may reach, besides public addresses. "
            "Loopback, link-local, unspecified and multicast addresses stay refused even when listed."
        ),
    )

    SANDBOX_URL: HttpUrl = Field(default=HttpUrl("http://sandbox:8000"), description="URL of the sandbox service")
    SANDBOX_COMMAND_POLICY_DISALLOW: tuple[str, ...] = Field(
        default=(),
        description=(
            "Global list of additional bash command rules to block before sandbox execution. "
            "Each entry is a command name plus arguments that must follow it in order, not necessarily "
            "adjacent, e.g. 'rm -rf'. "
            "Built-in safety rules always apply and cannot be removed via this setting."
        ),
    )
    SANDBOX_COMMAND_POLICY_ALLOW: tuple[str, ...] = Field(
        default=(),
        description=(
            "Global list of bash command rules to permit. Has no effect: built-in rules and "
            "SANDBOX_COMMAND_POLICY_DISALLOW take precedence, and every other command is already allowed."
        ),
    )


settings = CoreSettings()
