from __future__ import annotations

import functools
import json
import logging
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar
from zoneinfo import ZoneInfo

from get_docker_secret import get_docker_secret
from pydantic import SecretStr

from core.constants import DEFAULT_TIME_ZONE, ModelName

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import tzinfo
    from ipaddress import IPv4Network, IPv6Network

    from django.utils.translation import override

    from core.model_choice import ModelChoice
    from core.models import SiteConfiguration

logger = logging.getLogger("daiv.core")

# Docker secrets are static for the lifetime of the container, so we cache
# lookups to avoid a file-open attempt on every SiteSettings attribute access.
_SENTINEL = object()
_docker_secret_cache: dict[str, str | None] = {}


def _get_docker_secret_cached(name: str) -> str | None:
    """Cached wrapper around ``get_docker_secret`` to avoid repeated file I/O."""
    cached = _docker_secret_cache.get(name, _SENTINEL)
    if cached is not _SENTINEL:
        return cached  # type: ignore[return-value]  # ty: ignore[invalid-explicit-return]
    value = get_docker_secret(name, default=None)
    _docker_secret_cache[name] = value
    return value


def _parse_auth_headers_json(raw: str) -> dict[str, dict[str, SecretStr]]:
    """
    Parse the ``DAIV_WEB_FETCH_AUTH_HEADERS`` env value.

    Returns ``{}`` on missing / malformed / wrong-shape input. Logs an error
    when the env var is set but unparseable so misconfiguration is visible
    to operators — auth headers are silently skipped otherwise. Domains are
    lower-cased to match ``WebFetchAuthHeaderForm.clean_domain``.
    """
    from pydantic import TypeAdapter, ValidationError

    if not raw:
        return {}
    try:
        decoded = TypeAdapter(dict[str, dict[str, str]]).validate_json(raw)
    except json.JSONDecodeError, ValidationError:
        logger.exception("DAIV_WEB_FETCH_AUTH_HEADERS could not be parsed; ignoring.")
        return {}

    return {
        domain.lower(): {name: SecretStr(value) for name, value in headers.items()}
        for domain, headers in decoded.items()
    }


MODEL_MAP_FIELDS = frozenset({"agent_skill_models", "agent_subagent_models"})
LEGACY_EXPLORE_MODEL_ENV = "DAIV_AGENT_EXPLORE_MODEL_NAME"
NETWORK_LIST_FIELDS = frozenset({"allowed_internal_networks"})


def _parse_networks(entries: object, source: str) -> tuple[IPv4Network | IPv6Network, ...]:
    """``entries`` as networks. Anything else is logged and allows no network, so a mistake refuses internal
    addresses instead of opening the wrong ones."""
    from core.ssrf import parse_network

    if isinstance(entries, list) and all(isinstance(entry, str) for entry in entries):
        try:
            return tuple(parse_network(entry) for entry in entries)
        except ValueError as exc:
            reason = str(exc)
    else:
        reason = "not a list of strings"
    logger.error(
        "%s must list networks in CIDR notation, such as 10.20.0.0/16 (%s); allowing no internal networks.",
        source,
        reason,
    )
    return ()


def _parse_networks_json(raw: str, env_var: str) -> tuple[IPv4Network | IPv6Network, ...]:
    """Parse a JSON array of networks from ``env_var``; an empty value allows none."""
    if not raw.strip():
        return ()
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        decoded = None
    return _parse_networks(decoded, env_var)


def _parse_model_map_json(raw: str, env_var: str) -> dict[str, ModelChoice]:
    """Parse a ``{name: model spec or {model, thinking_level}}`` env value; an unset entry is dropped, and malformed
    JSON is logged and treated as ``{}``."""
    from core.model_choice import parse_model_choices

    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        logger.exception("%s could not be parsed as a JSON object of model choices; ignoring.", env_var)
        return {}
    return parse_model_choices(decoded, source=env_var)


def _with_legacy_explore_model(subagent_models: dict[str, ModelChoice]) -> dict[str, ModelChoice]:
    """``subagent_models`` with ``DAIV_AGENT_EXPLORE_MODEL_NAME`` as its ``explore`` entry's model when it has none, so
    an upgrade does not silently move explore off the model the operator chose; logged at ERROR the first time it is
    read until the operator moves it."""
    from core.model_choice import EMPTY_CHOICE, ModelChoice

    existing = subagent_models.get("explore", EMPTY_CHOICE)
    if existing.model:
        return subagent_models
    first_read = LEGACY_EXPLORE_MODEL_ENV not in _docker_secret_cache
    if not (legacy := _get_docker_secret_cached(LEGACY_EXPLORE_MODEL_ENV)):
        return subagent_models
    if first_read:
        logger.error(
            '%s is deprecated: it is read as the "explore" entry of DAIV_AGENT_SUBAGENT_MODELS until it is removed. '
            "Move it there.",
            LEGACY_EXPLORE_MODEL_ENV,
        )
    return {**subagent_models, "explore": existing.over(ModelChoice(model=legacy))}


def legacy_explore_model() -> str:
    """The model ``DAIV_AGENT_EXPLORE_MODEL_NAME`` gives explore while no entry names one; empty when unset."""
    choice = _with_legacy_explore_model({}).get("explore")
    return choice.model if choice else ""


def _build_field_defaults() -> dict[str, Any]:
    """Build the defaults dict at first access, so importing this module never loads ``core.models``."""
    from django.conf import settings

    from core.models import ThinkingLevelChoices, WebSearchEngineChoices

    return {
        # General
        "time_zone": DEFAULT_TIME_ZONE,
        "language": settings.LANGUAGE_CODE,
        # Agent
        "agent_model_name": ModelName.CLAUDE_SONNET_5_5,
        "agent_fallback_model_name": ModelName.GPT_6_1_SOL,
        "agent_thinking_level": ThinkingLevelChoices.MEDIUM,
        # Independent from agent_thinking_level — same default by coincidence, not coupling.
        "agent_fallback_thinking_level": ThinkingLevelChoices.MEDIUM,
        "agent_max_model_name": ModelName.CLAUDE_OPUS_5_5,
        "agent_max_thinking_level": ThinkingLevelChoices.HIGH,
        "agent_recursion_limit": 500,
        "agent_skill_models": {},
        "agent_subagent_models": {},
        "model_request_timeout_seconds": 120,
        # Not 1: langchain-anthropic shares its httpx client process-wide, so a worker task's first call
        # can spend a retry on a pooled connection left behind by the previous task's event loop.
        "model_max_retries": 2,
        "suggest_context_file_enabled": True,
        "session_link_enabled": True,
        # Diff to Metadata — successors of gemini-3.7-flash and deepseek-v4-flash, which scored best on the
        # diff_to_metadata suite; re-score with DAIV_EVAL_ALL_MODELS=1 before changing them.
        "diff_to_metadata_model_name": ModelName.GEMINI_3_8_FLASH,
        "diff_to_metadata_fallback_model_name": ModelName.DEEPSEEK_V4_1_FLASH,
        # Titling
        "titling_model_name": ModelName.GPT_6_LUNA,
        "titling_fallback_model_name": ModelName.CLAUDE_HAIKU_5_5,
        # Memory — the min_pending / max_lines / max_bytes literals here are mirrored by the
        # module constants in memory.constants (parity-tested in tests/unit_tests/memory/test_constants.py).
        "memory_enabled": True,
        "memory_extraction_model_name": ModelName.GPT_6_LUNA,
        "memory_extraction_fallback_model_name": ModelName.CLAUDE_HAIKU_5_5,
        "memory_consolidation_model_name": None,
        "memory_consolidation_min_pending": 10,
        "memory_consolidation_max_pending_age_days": 7,
        "memory_consolidation_min_interval_hours": 24,
        "memory_max_lines": 200,
        "memory_max_bytes": 10_240,
        # Run classifier
        "run_classifier_model_name": ModelName.GPT_6_LUNA,
        "run_classifier_fallback_model_name": ModelName.CLAUDE_HAIKU_5_5,
        # Web Search
        "web_search_enabled": True,
        "web_search_max_results": 5,
        "web_search_engine": WebSearchEngineChoices.DUCKDUCKGO,
        "web_search_searxng_url": None,
        "web_search_searxng_timeout_seconds": 15,
        # Web Fetch
        "web_fetch_enabled": True,
        "web_fetch_model_name": ModelName.CLAUDE_HAIKU_5_5,
        "web_fetch_fallback_model_name": ModelName.GPT_6_LUNA,
        "web_fetch_cache_ttl_seconds": 900,
        "web_fetch_timeout_seconds": 15,
        "web_fetch_max_content_chars": 50_000,
        "allowed_internal_networks": (),
        # Sandbox
        "sandbox_timeout": 600,
        "sandbox_browser_enabled": False,
        "sandbox_browser_memory_bytes": 1_073_741_824,
        "sandbox_browser_cpus": 1.0,
        # Jobs
        "jobs_throttle_rate": "20/hour",
        "jobs_max_session_repositories": 5,
        "jobs_max_handoff_repositories": 20,
        # Pipeline watch
        "pipeline_watch_enabled": True,
        "pipeline_watch_max_attempts": 3,
        # Authentication
        "auth_login_enabled": False,
        "auth_signup_open": False,
        "auth_client_id": None,
        "auth_gitlab_url": "https://gitlab.com",
        "auth_gitlab_server_url": None,
        # Rocket Chat
        "rocketchat_enabled": False,
        "rocketchat_url": None,
        "rocketchat_user_id": None,
        # Telegram — the two encrypted fields get no default entry; ``__getattr__``
        # admits them through ``ENCRYPTED_FIELDS`` instead.
        "telegram_enabled": False,
        "telegram_bot_username": None,
    }


@functools.cache
def _get_field_defaults() -> dict[str, Any]:
    return _build_field_defaults()


@dataclass(frozen=True)
class _Unresolved:
    error: ValueError


@dataclass(frozen=True, kw_only=True)
class SiteSnapshot:
    """Every field in ``FIELD_DEFAULTS``, resolved together by :meth:`SiteSettings.snapshot`.

    Secrets stay out: code that needs one reads it from ``site_settings`` where it is used. A field whose env var does
    not parse raises its ``ValueError`` when read, as attribute access on ``site_settings`` does, and only then.
    """

    time_zone: str
    language: str
    agent_model_name: str
    agent_fallback_model_name: str
    agent_thinking_level: str
    agent_fallback_thinking_level: str
    agent_max_model_name: str
    agent_max_thinking_level: str
    agent_recursion_limit: int
    agent_skill_models: Mapping[str, ModelChoice]
    agent_subagent_models: Mapping[str, ModelChoice]
    model_request_timeout_seconds: int
    model_max_retries: int
    suggest_context_file_enabled: bool
    session_link_enabled: bool
    diff_to_metadata_model_name: str
    diff_to_metadata_fallback_model_name: str
    titling_model_name: str
    titling_fallback_model_name: str
    memory_enabled: bool
    memory_extraction_model_name: str
    memory_extraction_fallback_model_name: str
    memory_consolidation_model_name: str | None
    memory_consolidation_min_pending: int
    memory_consolidation_max_pending_age_days: int
    memory_consolidation_min_interval_hours: int
    memory_max_lines: int
    memory_max_bytes: int
    run_classifier_model_name: str
    run_classifier_fallback_model_name: str
    web_search_enabled: bool
    web_search_max_results: int
    web_search_engine: str
    web_search_searxng_url: str | None
    web_search_searxng_timeout_seconds: int
    web_fetch_enabled: bool
    web_fetch_model_name: str
    web_fetch_fallback_model_name: str
    web_fetch_cache_ttl_seconds: int
    web_fetch_timeout_seconds: int
    web_fetch_max_content_chars: int
    allowed_internal_networks: tuple[IPv4Network | IPv6Network, ...]
    sandbox_timeout: float
    sandbox_browser_enabled: bool
    sandbox_browser_memory_bytes: int
    sandbox_browser_cpus: float
    jobs_throttle_rate: str
    jobs_max_session_repositories: int
    jobs_max_handoff_repositories: int
    pipeline_watch_enabled: bool
    pipeline_watch_max_attempts: int
    auth_login_enabled: bool
    auth_signup_open: bool
    auth_client_id: str | None
    auth_gitlab_url: str
    auth_gitlab_server_url: str | None
    rocketchat_enabled: bool
    rocketchat_url: str | None
    rocketchat_user_id: str | None
    telegram_enabled: bool
    telegram_bot_username: str | None

    def __getattribute__(self, name: str) -> Any:
        value = super().__getattribute__(name)
        if isinstance(value, _Unresolved):
            raise ValueError(*value.error.args) from value.error
        return value

    def __repr__(self) -> str:
        return f"SiteSnapshot({', '.join(f'{name}={value!r}' for name, value in vars(self).items())})"


class SiteSettings:
    """
    Unified accessor for site-wide configurable settings backed by
    :class:`~core.models.SiteConfiguration`.

    Priority chain (highest to lowest):
        1. Docker secret or environment variable (hard override — UI shows field as locked)
        2. Database value (non-null and non-empty, except that ``""`` is Off in ``OFF_FIELDS``)
        3. Field defaults (hardcoded fallback)
    """

    # Env var names that don't follow the ``DAIV_{field.upper()}`` convention.
    ENV_VAR_OVERRIDES: ClassVar[dict[str, str]] = {
        "auth_client_id": "ALLAUTH_CLIENT_ID",
        "auth_client_secret": "ALLAUTH_CLIENT_SECRET",
        "auth_gitlab_url": "ALLAUTH_GITLAB_URL",
        "auth_gitlab_server_url": "ALLAUTH_GITLAB_SERVER_URL",
    }

    @property
    def FIELD_DEFAULTS(self) -> dict[str, Any]:  # noqa: N802
        """Effective defaults for every configurable field (lazy-loaded to avoid import-time issues)."""
        return _get_field_defaults()

    @property
    def web_fetch_auth_headers(self) -> dict[str, dict[str, SecretStr]]:
        """
        Per-domain HTTP headers used by ``web_fetch``.

        Priority: env var ``DAIV_WEB_FETCH_AUTH_HEADERS`` (JSON) > DB rows > ``{}``.
        """
        from core.models import WebFetchAuthHeader

        raw = _get_docker_secret_cached("DAIV_WEB_FETCH_AUTH_HEADERS")
        if raw is not None:
            return _parse_auth_headers_json(raw)
        return WebFetchAuthHeader.get_cached()

    @property
    def tzinfo(self) -> ZoneInfo:
        """The instance's time zone, ``time_zone``, which schedules are computed in."""
        return ZoneInfo(self.time_zone)

    def activation_tzinfo(self, get_config: Callable[[], SiteConfiguration | None] | None = None) -> tzinfo:  # ty: ignore[invalid-type-form]
        """The zone pages, tasks and chat runs activate: :attr:`tzinfo`, or the process's default zone when it cannot
        be read, so an unreachable cache or database does not stop them. ``get_config`` is as :meth:`resolve` takes
        it, the cached row by default."""
        from django.utils import timezone

        from core.models import SiteConfiguration

        try:
            return ZoneInfo(self.resolve("time_zone", get_config or SiteConfiguration.get_cached))
        except Exception:
            logger.exception("Could not read the instance's time zone; using the default zone")
            return timezone.get_default_timezone()

    def reader_language(
        self, account_language: str = "", get_config: Callable[[], SiteConfiguration | None] | None = None
    ) -> str:
        """The language a reader's text is written in. Never raises, so a reader with no account language still gets a
        page while the configuration cannot be read. ``get_config`` is as for :meth:`activation_tzinfo`."""
        from django.conf import settings

        from core.languages import is_shipped
        from core.models import SiteConfiguration

        if is_shipped(account_language):
            return account_language
        try:
            instance_default = self.resolve("language", get_config or SiteConfiguration.get_cached)
        except Exception:
            logger.exception("Could not read the instance default; using %s", settings.LANGUAGE_CODE)
            return settings.LANGUAGE_CODE
        return instance_default if is_shipped(instance_default) else settings.LANGUAGE_CODE

    def in_instance_default(self) -> override:
        """Activate the instance default, the language of what DAIV posts on GitLab and GitHub, for a ``with`` block."""
        from django.utils.translation import override

        return override(self.reader_language())

    def __getattr__(self, name: str) -> Any:
        from core.models import SiteConfiguration

        # Only handle known configurable fields
        if name not in _get_field_defaults() and name not in SiteConfiguration.ENCRYPTED_FIELDS:
            raise AttributeError(f"SiteSettings has no field '{name}'")

        return self.resolve(name, SiteConfiguration.get_cached)

    def snapshot(self) -> SiteSnapshot:
        """Every field in ``FIELD_DEFAULTS``, resolved from one ``SiteConfiguration.get_cached()``.

        Safe from async code for the same reason attribute access is: ``get_cached`` does the thread hop.
        """
        from core.models import SiteConfiguration

        config = SiteConfiguration.get_cached()
        values: dict[str, Any] = {}
        for name in _get_field_defaults():
            try:
                values[name] = self.resolve(name, lambda: config)
            except ValueError as error:
                values[name] = _Unresolved(error)
        return SiteSnapshot(**values)

    def resolve(self, name: str, get_config: Callable[[], SiteConfiguration | None]) -> Any:
        """Resolve one field; ``get_config`` returns the row to read, such as one the caller locks, instead of the
        cached one, and is called only when no env var or Docker secret sets the field."""
        value = self._resolve_value(name, get_config)
        if name == "agent_subagent_models":
            value = _with_legacy_explore_model(value)
        return MappingProxyType(dict(value)) if isinstance(value, dict) else value

    def _resolve_value(self, name: str, get_config: Callable[[], SiteConfiguration | None]) -> Any:
        from core.model_choice import parse_model_choices
        from core.models import OFF, THINKING_OFF, SiteConfiguration

        # 1. Docker secret / environment variable wins
        env_value = _get_docker_secret_cached(self.get_env_var_name(name))
        if env_value is not None:
            if name in SiteConfiguration.ENCRYPTED_FIELDS:
                return SecretStr(env_value)
            if name in SiteConfiguration.THINKING_LEVEL_FIELDS:
                level = env_value.strip().lower()
                return "" if level == THINKING_OFF else level
            if name in SiteConfiguration.OFF_FIELDS and env_value.strip().lower() == OFF:
                return ""
            if name in MODEL_MAP_FIELDS:
                return _parse_model_map_json(env_value, self.get_env_var_name(name))
            if name in NETWORK_LIST_FIELDS:
                return _parse_networks_json(env_value, self.get_env_var_name(name))
            field = SiteConfiguration._meta.get_field(name)
            return self._parse_env_value(env_value, field)

        # 2. Database value (non-null; non-empty unless "" means Off)
        config = get_config()
        if config is not None:
            db_value = getattr(config, name, None)
            if db_value is not None and (db_value != "" or name in SiteConfiguration.OFF_FIELDS):
                if name in SiteConfiguration.ENCRYPTED_FIELDS:
                    return SecretStr(db_value)
                if name in MODEL_MAP_FIELDS:
                    return parse_model_choices(db_value, source=f"site {name}")
                if name in NETWORK_LIST_FIELDS:
                    lines = [line.strip() for line in db_value.splitlines() if line.strip()]
                    return _parse_networks(lines, f"The stored {name}")
                return db_value

        # 3. Hardcoded default
        return _get_field_defaults().get(name)

    def get_env_var_name(self, name: str) -> str:
        """Return the environment variable name for a configurable field."""
        return self.ENV_VAR_OVERRIDES.get(name, f"DAIV_{name.upper()}")

    def is_env_locked(self, name: str) -> bool:
        """Check if a field is locked by an environment variable or Docker secret."""
        return _get_docker_secret_cached(self.get_env_var_name(name)) is not None

    def get_defaults(self) -> dict[str, str]:
        """Return all defaults formatted as strings (for form placeholders)."""
        return {k: str(v) for k, v in _get_field_defaults().items() if v is not None}

    @staticmethod
    def _parse_env_value(value: str, field: Any) -> Any:
        """Coerce a string environment variable to the model field's type."""
        from django.db import models

        try:
            if isinstance(field, models.BooleanField):
                return value.lower() in ("true", "1", "yes", "on")
            # Every int width, not a roster of them: PositiveSmallIntegerField is a sibling of
            # PositiveIntegerField, not a subclass, so a roster silently returns the raw string.
            if isinstance(field, models.IntegerField):
                return int(value)
            if isinstance(field, models.FloatField):
                return float(value)
        except (ValueError, TypeError) as e:
            raise ValueError(
                f"Cannot parse env var value '{value}' as {type(field).__name__} for field '{field.name}': {e}"
            ) from e
        return value


site_settings = SiteSettings()
