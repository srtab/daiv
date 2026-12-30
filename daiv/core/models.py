# ruff: noqa: DJ001 — null=True on string fields is intentional; NULL means "use env/default".
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import fnmatch
import functools
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, ClassVar

from django.core.cache import cache
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import connections, models, transaction
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from core.languages import language_choices
from core.validators import validate_searxng_url, validate_time_zone

if TYPE_CHECKING:
    from datetime import datetime

    from django_stubs_ext import StrOrPromise
    from pydantic import SecretStr

logger = logging.getLogger("daiv.core")

SITE_CONFIGURATION_CACHE_KEY = "site_configuration"
SITE_CONFIGURATION_CACHE_TIMEOUT = 60 * 5  # 5 minutes

WEB_FETCH_AUTH_HEADERS_CACHE_KEY = "web_fetch_auth_headers"
WEB_FETCH_AUTH_HEADERS_CACHE_TIMEOUT = 60 * 5  # 5 minutes

PROVIDERS_CACHE_KEY = "providers"
PROVIDERS_CACHE_TIMEOUT = 60 * 5  # 5 minutes
PROVIDER_FAILURE_TTL = timedelta(hours=24)


def close_old_connections_outside_transactions() -> None:
    """``close_old_connections`` for the cache loaders, which may run inside a caller's transaction: closing that
    connection hands it back to the pool mid-transaction, and the caller's next query fails."""
    for conn in connections.all(initialized_only=True):
        if not conn.in_atomic_block:
            conn.close_if_unusable_or_obsolete()


@dataclass(frozen=True)
class FieldGroup:
    """Definition of a configuration field group for template rendering."""

    key: str
    title: StrOrPromise
    category: StrOrPromise
    match: tuple[str, ...] = ()
    icon: str = ""
    fields: tuple[str, ...] = ()
    toggle_field: str = ""


class ThinkingLevelChoices(models.TextChoices):
    MINIMAL = "minimal", _("Minimal")
    LOW = "low", _("Low")
    MEDIUM = "medium", _("Medium")
    HIGH = "high", _("High")
    XHIGH = "xhigh", _("Extra high")


THINKING_OFF = "off"
THINKING_OFF_LABEL = pgettext_lazy("switch", "Off")
MODEL_OFF = "off"


class LoadStatus(models.TextChoices):
    """When a run loads what its owner installed: an MCP server or a plugin."""

    ACTIVE = "active", _("Active")
    ON_DEMAND = "on-demand", _("On-demand")
    DISABLED = "disabled", _("Disabled")

    @property
    def tone(self) -> str:
        """The ``status-dot-*`` / ``status-badge-*`` colour this status shows in."""
        return {"active": "success", "on-demand": "running", "disabled": "pending"}[self.value]


class WebSearchEngineChoices(models.TextChoices):
    DUCKDUCKGO = "duckduckgo", _("DuckDuckGo")
    TAVILY = "tavily", _("Tavily")
    SEARXNG = "searxng", _("SearXNG")


class ProviderType(models.TextChoices):
    OPENAI = "openai", _("OpenAI")
    ANTHROPIC = "anthropic", _("Anthropic")
    GOOGLE_GENAI = "google_genai", _("Google Gemini")
    OPENROUTER = "openrouter", _("OpenRouter")


class ProviderFailureKind(models.TextChoices):
    OUT_OF_CREDITS = "out_of_credits", _("Out of credits")
    SPEND_LIMIT_REACHED = "spend_limit_reached", _("Spending limit reached")
    AUTH_FAILED = "auth_failed", _("Authentication failed")
    RATE_LIMITED = "rate_limited", _("Rate limited")
    PROVIDER_UNAVAILABLE = "provider_unavailable", _("Provider unavailable")


class SingletonManager(models.Manager["SiteConfiguration"]):
    """
    Manager that ensures only one row (pk=1) exists.
    """

    def get_instance(self) -> SiteConfiguration:
        instance, _ = self.get_or_create(pk=1)
        return instance


class EncryptedFieldDescriptor:
    """
    Descriptor that transparently encrypts on set and decrypts on get
    for fields storing values encrypted by :mod:`core.encryption` in the database.
    """

    def __init__(self, field_name: str):
        self.field_name = field_name
        self.db_column = f"_{field_name}_encrypted"

    def __set_name__(self, owner: type, name: str):
        self.attr_name = name

    def __get__(self, obj: SiteConfiguration | None, objtype: type | None = None) -> str | None:
        if obj is None:
            return self  # type: ignore[return-value]  # ty: ignore[invalid-explicit-return]
        raw = getattr(obj, self.db_column, None)
        if raw is None:
            return None
        from cryptography.fernet import InvalidToken

        from core.encryption import DecryptionError, decrypt_value

        try:
            return decrypt_value(raw)
        except InvalidToken as err:
            logger.exception(
                "Failed to decrypt field '%s': invalid token (key rotation or data corruption). "
                "Re-enter the secret through the configuration UI or check DAIV_ENCRYPTION_KEY.",
                self.field_name,
            )
            raise DecryptionError(
                f"Failed to decrypt field '{self.field_name}'. The encryption key may have rotated or the "
                "stored ciphertext is corrupt. Re-enter the secret or restore DAIV_ENCRYPTION_KEY."
            ) from err

    def __set__(self, obj: SiteConfiguration, value: str | None):
        if value is None or value == "":
            setattr(obj, self.db_column, None)
            return
        from core.encryption import encrypt_value

        setattr(obj, self.db_column, encrypt_value(value))


class EncryptedJSONFieldDescriptor:
    """
    Descriptor that transparently JSON-serializes then encrypts on set,
    and decrypts then JSON-deserializes on get. Storage column convention is
    ``_<field_name>_encrypted`` (TextField).

    Raises :class:`core.encryption.DecryptionError` on get when the stored
    ciphertext cannot be decrypted (e.g. key rotation or corruption). This is
    distinct from "no value stored" (returns ``None``) so callers that
    round-trip secrets through a read-modify-write cycle don't silently
    obliterate still-valid ciphertext.
    """

    def __init__(self, field_name: str):
        self.field_name = field_name
        self.db_column = f"_{field_name}_encrypted"

    def __set_name__(self, owner: type, name: str):
        self.attr_name = name

    def __get__(self, obj, objtype=None):
        if obj is None:
            return self  # type: ignore[return-value]
        raw = getattr(obj, self.db_column, None)
        if raw is None:
            return None
        import json

        from cryptography.fernet import InvalidToken

        from core.encryption import DecryptionError, decrypt_value

        try:
            return json.loads(decrypt_value(raw))
        except InvalidToken as err:
            logger.exception("Failed to decrypt JSON field '%s' (key rotation or corruption).", self.field_name)
            raise DecryptionError(
                f"Failed to decrypt JSON field '{self.field_name}'. The encryption key may have rotated or the "
                "stored ciphertext is corrupt. Re-enter the value or restore DAIV_ENCRYPTION_KEY."
            ) from err

    def __set__(self, obj, value):
        if value is None:
            setattr(obj, self.db_column, None)
            return
        import json

        from core.encryption import encrypt_value

        setattr(obj, self.db_column, encrypt_value(json.dumps(value, separators=(",", ":"))))


class SiteConfiguration(models.Model):
    """
    Singleton model storing site-wide configuration that can be managed through the UI.

    All fields are nullable — ``NULL`` means "use the environment variable or Pydantic default".
    """

    # -- General --
    time_zone = models.CharField(
        _("time zone"),
        max_length=64,
        blank=True,
        null=True,
        validators=[validate_time_zone],
        help_text=_(
            "The IANA time zone DAIV reads and shows times in, such as Europe/Berlin: schedule times, day boundaries "
            "and the agent's date. Schedules keep their clock times in a new zone, and their next runs move."
        ),
    )
    language = models.CharField(
        pgettext_lazy("interface language", "language"),
        max_length=16,
        blank=True,
        null=True,
        choices=language_choices,
        help_text=_(
            "Used for anyone who hasn't chosen a language in Preferences, for the sign-in pages, and for the "
            "comments DAIV posts on GitLab and GitHub. It doesn't change the language the agent replies in, and the "
            "public pages and the blog stay in English. This page switches too, unless you chose your own."
        ),
    )

    # -- Agent Models --
    agent_model_name = models.CharField(
        _("model"), max_length=255, blank=True, null=True, help_text=_("Primary model for agent tasks.")
    )
    agent_fallback_model_name = models.CharField(
        _("fallback model"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Fallback model when the primary model fails."),
    )
    agent_fallback_thinking_level = models.CharField(
        _("fallback thinking level"),
        max_length=10,
        blank=True,
        null=True,
        choices=ThinkingLevelChoices.choices,
        help_text=_("Thinking depth applied to the fallback model. Independent of the primary thinking level."),
    )
    agent_thinking_level = models.CharField(
        _("thinking level"),
        max_length=10,
        blank=True,
        null=True,
        choices=ThinkingLevelChoices.choices,
        help_text=_(
            "Extended thinking depth for agent tasks. Choose Off to disable thinking; leave unset to use the default."
        ),
    )
    agent_max_model_name = models.CharField(
        _("max model"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Model for tasks when the daiv-max label is present."),
    )
    agent_max_thinking_level = models.CharField(
        _("max thinking level"),
        max_length=10,
        blank=True,
        null=True,
        choices=ThinkingLevelChoices.choices,
        help_text=_(
            "Thinking depth for daiv-max tasks. Choose Off to disable thinking; leave unset to use the default."
        ),
    )
    agent_recursion_limit = models.PositiveIntegerField(
        _("recursion limit"),
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
        help_text=_("Maximum recursion depth for agent loops."),
    )
    agent_skill_models = models.JSONField(
        _("skill models"),
        default=dict,
        blank=True,
        help_text=_('JSON object `{skill name: model spec, or {"model", "thinking_level"}}`: what each runs on.'),
    )
    agent_subagent_models = models.JSONField(
        _("subagent models"),
        default=dict,
        blank=True,
        help_text=_('JSON object `{subagent name: model spec, or {"model", "thinking_level"}}`: what each runs on.'),
    )
    model_request_timeout_seconds = models.PositiveIntegerField(
        _("model request timeout"),
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
        help_text=_(
            "Per-request timeout for LLM API calls, in seconds. Applies to every provider without a response"
            " timeout of its own."
        ),
    )
    model_max_retries = models.PositiveIntegerField(
        _("model max retries"),
        blank=True,
        null=True,
        validators=[MinValueValidator(0)],
        help_text=_("Retries for a failed LLM API call before the error propagates. Applies to every provider."),
    )
    pipeline_watch_enabled = models.BooleanField(
        _("pipeline watch enabled"),
        blank=True,
        null=True,
        help_text=_("Watch CI on merge requests DAIV publishes and try to fix failures."),
    )
    pipeline_watch_max_attempts = models.PositiveSmallIntegerField(
        _("pipeline watch max attempts"),
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
        help_text=_("How many fix attempts to spend on one merge request before handing back."),
    )

    # -- Commit & PR Writer --
    diff_to_metadata_model_name = models.CharField(
        _("model"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Model for generating commit messages and PR descriptions from diffs."),
    )
    diff_to_metadata_fallback_model_name = models.CharField(
        _("fallback model"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Fallback model used when the primary fails."),
    )

    # -- Titling --
    titling_model_name = models.CharField(
        _("model"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Model for generating chat thread and activity titles from prompts."),
    )
    titling_fallback_model_name = models.CharField(
        _("fallback model"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Fallback model used when the primary fails."),
    )

    # -- Memory --
    memory_enabled = models.BooleanField(
        _("memory enabled"),
        null=True,
        help_text=_(
            "Capture learnings from finished runs, consolidate them, and inject them into future runs."
            " A per-repository .daiv.yml flag can still opt an individual repository out."
        ),
    )
    memory_extraction_model_name = models.CharField(
        _("extraction model"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Cheap model that extracts candidate observations from each finished run's transcript."),
    )
    memory_extraction_fallback_model_name = models.CharField(
        _("extraction fallback model"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Fallback model when the extraction model fails."),
    )
    memory_consolidation_model_name = models.CharField(
        _("consolidation model"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Model that rewrites the memory document. Leave empty to reuse the repository's agent model."),
    )
    memory_consolidation_min_pending = models.PositiveIntegerField(
        _("consolidation threshold"),
        blank=True,
        null=True,
        validators=[MinValueValidator(0)],
        help_text=_(
            "Consolidate once at least this many pending observations have accumulated "
            "(subject to the consolidation interval below)."
        ),
    )
    memory_consolidation_max_pending_age_days = models.PositiveIntegerField(
        _("consolidation flush age (days)"),
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
        help_text=_(
            "Consolidate a repository that is still below the threshold above once its oldest "
            "pending observation reaches this age, so low-volume repositories still form memory."
        ),
    )
    memory_consolidation_min_interval_hours = models.PositiveIntegerField(
        _("consolidation interval (hours)"),
        blank=True,
        null=True,
        validators=[MinValueValidator(0)],
        help_text=_("Minimum hours between consolidations for the same repository."),
    )
    memory_max_lines = models.PositiveIntegerField(
        _("memory max lines"),
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
        help_text=_("Cap on the memory document length in lines; entries beyond it are evicted."),
    )
    memory_max_bytes = models.PositiveIntegerField(
        _("memory max bytes"),
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
        help_text=_("Cap on the memory document size in bytes; entries beyond it are evicted."),
    )

    # -- Run Classifier --
    run_classifier_model_name = models.CharField(
        _("classifier model"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Model that classifies each finished scheduled run's report into an envelope."),
    )
    run_classifier_fallback_model_name = models.CharField(
        _("classifier fallback model"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Fallback model when the classifier model fails."),
    )

    # -- Web Search --
    web_search_enabled = models.BooleanField(
        _("web search enabled"), null=True, help_text=_("Enable or disable the web search tool.")
    )
    web_search_max_results = models.PositiveIntegerField(
        _("web search max results"),
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
        help_text=_("Maximum number of results returned from web search."),
    )
    web_search_engine = models.CharField(
        _("web search engine"),
        max_length=20,
        blank=True,
        null=True,
        choices=WebSearchEngineChoices.choices,
        help_text=_("Search engine to use. Tavily requires an API key; SearXNG requires a search URL."),
    )
    web_search_searxng_url = models.CharField(
        _("SearXNG search URL"),
        max_length=2048,
        blank=True,
        null=True,
        validators=[validate_searxng_url],
        help_text=_(
            "Complete SearXNG search endpoint, including /search and any path prefix. "
            "Use http or https without credentials, query parameters or a fragment. JSON output must be enabled."
        ),
    )
    web_search_searxng_timeout_seconds = models.PositiveIntegerField(
        _("SearXNG request timeout"),
        blank=True,
        null=True,
        validators=[MinValueValidator(1), MaxValueValidator(120)],
        help_text=_("Timeout for SearXNG requests in seconds (1–120; default 15)."),
    )

    # -- Web Fetch --
    web_fetch_enabled = models.BooleanField(
        _("web fetch enabled"), null=True, help_text=_("Enable or disable the web fetch tool.")
    )
    web_fetch_model_name = models.CharField(
        _("web fetch model"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Model used to process fetched page content."),
    )
    web_fetch_fallback_model_name = models.CharField(
        _("web fetch fallback model"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Fallback model when the web fetch model fails or gives no answer."),
    )
    web_fetch_cache_ttl_seconds = models.PositiveIntegerField(
        _("web fetch cache TTL"),
        blank=True,
        null=True,
        validators=[MinValueValidator(0)],
        help_text=_("Cache time-to-live for fetched pages, in seconds."),
    )
    web_fetch_timeout_seconds = models.PositiveIntegerField(
        _("web fetch timeout"),
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
        help_text=_("HTTP timeout for web fetch requests, in seconds."),
    )
    web_fetch_max_content_chars = models.PositiveIntegerField(
        _("web fetch max content"),
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
        help_text=_("Maximum page content size (in characters) to analyze in one pass."),
    )

    # -- Internal networks --
    allowed_internal_networks = models.TextField(
        _("allowed internal networks"),
        blank=True,
        null=True,
        help_text=_(
            "Internal networks that web fetch and the MCP servers of members and plugins may reach besides public "
            "addresses, one per line in CIDR notation, such as 10.20.0.0/16. Every member can reach them through those "
            "tools, so never list DAIV's own Docker network. Loopback and link-local addresses stay refused."
        ),
    )

    # -- Sandbox --
    sandbox_timeout = models.FloatField(
        _("sandbox timeout"),
        blank=True,
        null=True,
        help_text=_(
            "Timeout for sandbox requests, in seconds. Also the longest timeout the agent can give a bash command."
        ),
    )
    sandbox_browser_enabled = models.BooleanField(
        _("browser"),
        null=True,
        help_text=_(
            "Let the agent use a headless browser in sandbox environments that turn Browser on. "
            "While it is off, no run gets a browser."
        ),
    )
    sandbox_browser_memory_bytes = models.PositiveBigIntegerField(
        _("browser memory"),
        blank=True,
        null=True,
        validators=[MinValueValidator(268_435_456)],
        help_text=_(
            "Memory limit of each run's browser in bytes, separate from the environment's. "
            "At least 268435456 (256 MiB)."
        ),
    )
    sandbox_browser_cpus = models.FloatField(
        _("browser CPUs"),
        blank=True,
        null=True,
        validators=[MinValueValidator(0.25)],
        help_text=_("CPU limit of each run's browser, separate from the environment's. At least 0.25."),
    )

    # -- Authentication --
    auth_login_enabled = models.BooleanField(
        _("enable OAuth login"),
        null=True,
        help_text=_("Allow users to sign in with their Git platform account (GitHub or GitLab)."),
    )
    auth_signup_open = models.BooleanField(
        _("open social signup"),
        null=True,
        help_text=_(
            "Allow anyone who authenticates via the configured Git platform to create an account."
            " When disabled, only users pre-created by an admin can sign in."
        ),
    )
    auth_client_id = models.CharField(
        _("OAuth client ID"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("OAuth application client ID for the configured Git platform."),
    )
    auth_gitlab_url = models.CharField(
        _("GitLab URL"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Browser-facing URL of your GitLab instance."),
    )
    auth_gitlab_server_url = models.CharField(
        _("GitLab server URL"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_(
            "Server-to-server URL for GitLab API calls (token exchange, profile fetch) in Docker-internal networks."
            " Leave empty to use the GitLab URL."
        ),
    )

    # -- Features --
    suggest_context_file_enabled = models.BooleanField(
        _("suggest context file"),
        null=True,
        help_text=_("Suggest creating a context file (e.g. AGENTS.md) on new merge requests."),
    )
    session_link_enabled = models.BooleanField(
        _("link sessions from merge requests"),
        null=True,
        help_text=_(
            "Link back to the DAIV sessions that produced the changes, from the descriptions of merge requests DAIV"
            " opens and from a DAIV-Session trailer on every commit. Disable to keep the DAIV URL off the git platform."
        ),
    )

    # -- Rate Limiting --
    jobs_throttle_rate = models.CharField(
        _("jobs throttle rate"),
        max_length=50,
        blank=True,
        null=True,
        help_text=_("Rate limit for job submissions per authenticated user (e.g. '20/hour')."),
    )
    jobs_max_session_repositories = models.PositiveSmallIntegerField(
        _("max repositories per session"),
        blank=True,
        null=True,
        validators=[MinValueValidator(2), MaxValueValidator(20)],
        help_text=_("How many repositories one shared session can hold, the main one included."),
    )
    jobs_max_handoff_repositories = models.PositiveSmallIntegerField(
        _("max repositories per hand-off"),
        blank=True,
        null=True,
        validators=[MinValueValidator(1), MaxValueValidator(100)],
        help_text=_(
            "How many repositories one hand-off, job submission, schedule or schedule template can take, one session "
            "each. Lowering it never stops a saved schedule."
        ),
    )

    # -- Rocket Chat --
    rocketchat_enabled = models.BooleanField(
        _("enable Rocket Chat"), null=True, help_text=_("Offer Rocket Chat as a notification channel for users.")
    )
    rocketchat_url = models.CharField(
        _("Rocket Chat URL"),
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Base URL of your Rocket Chat instance (e.g. https://rc.example.com)."),
    )
    rocketchat_user_id = models.CharField(
        _("Rocket.Chat account ID"),
        max_length=64,
        blank=True,
        null=True,
        help_text=_("The Rocket.Chat account's _id, sent as the X-User-Id header."),
    )

    # -- Telegram --
    telegram_enabled = models.BooleanField(
        _("enable Telegram"), null=True, help_text=_("Offer Telegram as a notification channel for users.")
    )
    telegram_bot_username = models.CharField(
        _("Telegram bot username"),
        max_length=64,
        blank=True,
        null=True,
        help_text=_("Derived from the bot token via getMe; not editable here."),
    )

    # -- API Keys / Secrets (encrypted at rest) --
    _web_search_api_key_encrypted = models.TextField(blank=True, null=True, editable=False)
    _sandbox_api_key_encrypted = models.TextField(blank=True, null=True, editable=False)
    _auth_client_secret_encrypted = models.TextField(blank=True, null=True, editable=False)
    _rocketchat_auth_token_encrypted = models.TextField(blank=True, null=True, editable=False)
    _telegram_bot_token_encrypted = models.TextField(blank=True, null=True, editable=False)
    _telegram_webhook_secret_encrypted = models.TextField(blank=True, null=True, editable=False)

    # Descriptors for transparent encrypt/decrypt
    web_search_api_key = EncryptedFieldDescriptor("web_search_api_key")
    sandbox_api_key = EncryptedFieldDescriptor("sandbox_api_key")
    auth_client_secret = EncryptedFieldDescriptor("auth_client_secret")
    rocketchat_auth_token = EncryptedFieldDescriptor("rocketchat_auth_token")
    telegram_bot_token = EncryptedFieldDescriptor("telegram_bot_token")
    telegram_webhook_secret = EncryptedFieldDescriptor("telegram_webhook_secret")

    MODEL_NAME_FIELDS: ClassVar[tuple[str, ...]] = (
        "agent_model_name",
        "agent_fallback_model_name",
        "agent_max_model_name",
        "diff_to_metadata_model_name",
        "diff_to_metadata_fallback_model_name",
        "titling_model_name",
        "titling_fallback_model_name",
        "memory_extraction_model_name",
        "memory_extraction_fallback_model_name",
        "memory_consolidation_model_name",
        "run_classifier_model_name",
        "run_classifier_fallback_model_name",
        "web_fetch_model_name",
        "web_fetch_fallback_model_name",
    )

    ENCRYPTED_FIELDS: ClassVar[tuple[str, ...]] = (
        "web_search_api_key",
        "sandbox_api_key",
        "auth_client_secret",
        "rocketchat_auth_token",
        "telegram_bot_token",
        "telegram_webhook_secret",
    )

    THINKING_OFF_FIELDS: ClassVar[frozenset[str]] = frozenset({"agent_thinking_level", "agent_max_thinking_level"})
    THINKING_LEVEL_FIELDS: ClassVar[frozenset[str]] = THINKING_OFF_FIELDS | {"agent_fallback_thinking_level"}
    MODEL_OFF_FIELDS: ClassVar[frozenset[str]] = frozenset({"web_fetch_fallback_model_name"})
    # Saved empty, these are off; any other field is unset and gets its default.
    OFF_FIELDS: ClassVar[frozenset[str]] = THINKING_OFF_FIELDS | MODEL_OFF_FIELDS

    FIELD_GROUPS: ClassVar[tuple[FieldGroup, ...]] = (
        FieldGroup(
            key="general", title=_("General"), match=("time_zone", "language"), icon="clock", category=_("General")
        ),
        FieldGroup(
            key="agent",
            title=_("Agent"),
            match=(
                "agent_*",
                "suggest_context_file_enabled",
                "session_link_enabled",
                "model_request_timeout_seconds",
                "model_max_retries",
            ),
            icon="agent",
            category=_("AI tasks"),
        ),
        FieldGroup(
            key="diff_to_metadata",
            title=_("Commit & PR Writer"),
            match=("diff_to_metadata_*",),
            icon="diff-to-metadata",
            category=_("AI tasks"),
        ),
        FieldGroup(key="titling", title=_("Titling"), match=("titling_*",), icon="chat-bubble", category=_("AI tasks")),
        FieldGroup(key="memory", title=_("Memory"), match=("memory_*",), icon="cpu-chip", category=_("AI tasks")),
        FieldGroup(
            key="run_classifier",
            title=_("Run classifier"),
            match=("run_classifier_*",),
            icon="cpu-chip",
            category=_("AI tasks"),
        ),
        FieldGroup(key="providers", title=_("Providers"), match=(), icon="providers", category=_("Models")),
        FieldGroup(
            key="web_search",
            title=_("Web Search"),
            match=("web_search_*",),
            icon="web-search",
            toggle_field="web_search_enabled",
            category=_("Agent tools"),
        ),
        FieldGroup(
            key="web_fetch",
            title=_("Web Fetch"),
            match=("web_fetch_*",),
            icon="web-fetch",
            toggle_field="web_fetch_enabled",
            category=_("Agent tools"),
        ),
        FieldGroup(
            key="internal_networks",
            title=_("Internal networks"),
            match=("allowed_internal_networks",),
            icon="lock-closed",
            category=_("Agent tools"),
        ),
        FieldGroup(key="sandbox", title=_("Sandbox"), match=("sandbox_*",), icon="sandbox", category=_("Runtime")),
        FieldGroup(key="jobs", title=_("Jobs"), match=("jobs_*",), icon="jobs", category=_("Runtime")),
        FieldGroup(
            key="pipeline_watch",
            title=_("Pipeline Watch"),
            match=("pipeline_watch_*",),
            icon="jobs",
            category=_("Runtime"),
        ),
        FieldGroup(
            key="rocketchat",
            title=_("Rocket Chat"),
            match=("rocketchat_*",),
            icon="rocketchat",
            toggle_field="rocketchat_enabled",
            category=_("Integrations"),
        ),
        FieldGroup(
            key="telegram",
            title=_("Telegram"),
            match=("telegram_*",),
            icon="telegram",
            toggle_field="telegram_enabled",
            category=_("Integrations"),
        ),
        FieldGroup(
            key="authentication",
            title=_("Authentication"),
            match=("auth_*",),
            icon="lock-closed",
            toggle_field="auth_login_enabled",
            category=_("Integrations"),
        ),
    )

    objects: SingletonManager = SingletonManager()

    class Meta:
        verbose_name = _("site configuration")
        verbose_name_plural = _("site configuration")

    def __str__(self) -> str:
        return "Site Configuration"

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.pk = 1
        super().save(*args, **kwargs)
        transaction.on_commit(self._invalidate_cache)

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        # Prevent deletion of the singleton
        raise RuntimeError("SiteConfiguration cannot be deleted.")

    def get_secret_hint(self, field_name: str) -> str | None:
        """
        Return a masked hint for an encrypted field, or ``None`` if not set or
        if the stored ciphertext cannot be decrypted (errors are already logged
        by the descriptor).

        Args:
            field_name: One of the ``ENCRYPTED_FIELDS`` names (e.g. ``"anthropic_api_key"``).
        """
        from core.encryption import DecryptionError, mask_secret

        try:
            value = getattr(self, field_name, None)
        except DecryptionError:
            return None
        if value is None:
            return None
        return mask_secret(value)

    # Multiple workers so concurrent async callers don't queue behind a single slow
    # DB/cache call and timeout.  The result is cached, so most calls resolve quickly;
    # extra threads are only needed when the cache is cold or the DB is slow.
    _executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)

    @classmethod
    def _fetch_from_cache_or_db(cls) -> SiteConfiguration | None:
        """
        Check the cache, then fall back to the database.

        This method is safe to call from any thread — it manages DB
        connections via ``close_old_connections`` (important when called
        from a ``ThreadPoolExecutor`` thread, which Django does not
        manage automatically).
        """
        cached = cache.get(SITE_CONFIGURATION_CACHE_KEY)
        if cached is not None and not cached.get_deferred_fields():
            # The cache backend pickles the instance, so a field added by a later
            # migration (e.g. ``model_request_timeout_seconds``) is absent from the
            # pickled ``__dict__`` and therefore deferred after unpickling. Accessing
            # such a field from the event loop would trigger a blocking
            # ``refresh_from_db`` (SynchronousOnlyOperation). Only a fully-loaded
            # cached instance is safe to return; a stale one falls through to the DB
            # path below, which re-caches a fresh instance.
            return cached

        try:
            close_old_connections_outside_transactions()
            instance = cls.objects.get_instance()
        except Exception:  # noqa: BLE001 — DB/cache may fail during startup or degraded state
            logger.exception("SiteConfiguration not available; falling back to defaults")
            return None
        finally:
            with contextlib.suppress(Exception):
                close_old_connections_outside_transactions()

        cache.set(SITE_CONFIGURATION_CACHE_KEY, instance, SITE_CONFIGURATION_CACHE_TIMEOUT)
        return instance

    @classmethod
    def get_cached(cls) -> SiteConfiguration | None:
        """
        Return the singleton from cache, falling back to the database.

        Works transparently in both sync and async contexts: when called
        from an async event loop, the entire lookup runs in a separate
        thread via a ``ThreadPoolExecutor`` to avoid
        ``SynchronousOnlyOperation``.

        The returned instance is always fully loaded (no deferred fields), so
        attribute access is safe from the event loop. ``_fetch_from_cache_or_db``
        rejects a stale cached instance that carries deferred fields (left
        behind when a migration adds a field after the instance was pickled)
        and rebuilds it from the database; any fast path added here must
        preserve that guarantee or route through ``_fetch_from_cache_or_db``.

        Returns ``None`` if the database is not yet available (e.g. during
        early startup or Django system checks).
        """
        # Detect async context — synchronous ORM calls are forbidden there.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return cls._fetch_from_cache_or_db()

        # Run the full lookup (cache check + DB fallback) in a separate
        # thread so neither the cache nor the ORM call violates Django's
        # async safety check.
        try:
            return cls._executor.submit(cls._fetch_from_cache_or_db).result(timeout=5)
        except concurrent.futures.TimeoutError:
            logger.error("SiteConfiguration lookup timed out (5s) in async context; falling back to defaults")
            return None
        except Exception:  # noqa: BLE001
            logger.exception("SiteConfiguration not available (async context); falling back to defaults")
            return None

    @classmethod
    @functools.cache
    def get_field_groups(cls) -> tuple[FieldGroup, ...]:
        """
        Return field groups with their ``fields`` lists resolved from
        model field names and :attr:`ENCRYPTED_FIELDS`.
        """
        # Collect all candidate field names, interleaving encrypted fields
        # next to sibling model fields so related fields stay together.
        all_fields = [
            f.name for f in cls._meta.get_fields() if f.name != "id" and not f.name.startswith("_") and f.concrete
        ]
        for enc_field in cls.ENCRYPTED_FIELDS:
            prefix = enc_field.rsplit("_", 2)[0]
            insert_at = len(all_fields)
            for i, name in enumerate(all_fields):
                if name.startswith(f"{prefix}_"):
                    insert_at = i + 1
            all_fields.insert(insert_at, enc_field)

        assigned: set[str] = set()
        groups: list[FieldGroup] = []
        for group_def in cls.FIELD_GROUPS:
            group_fields: list[str] = []
            for field_name in all_fields:
                if field_name in assigned:
                    continue
                if any(fnmatch.fnmatch(field_name, pattern) for pattern in group_def.match):
                    group_fields.append(field_name)
                    assigned.add(field_name)
            groups.append(
                FieldGroup(
                    key=group_def.key,
                    title=group_def.title,
                    match=group_def.match,
                    icon=group_def.icon,
                    fields=tuple(group_fields),
                    toggle_field=group_def.toggle_field,
                    category=group_def.category,
                )
            )
        return tuple(groups)

    @classmethod
    def get_group_by_key(cls, key: str) -> FieldGroup:
        """Return the ``FieldGroup`` with the given ``key``; raise ``KeyError`` if not found."""
        for group in cls.get_field_groups():
            if group.key == key:
                return group
        raise KeyError(key)

    @staticmethod
    def _invalidate_cache() -> None:
        cache.delete(SITE_CONFIGURATION_CACHE_KEY)
        logger.info("Invalidated site configuration cache")


class WebFetchAuthHeader(models.Model):
    """
    Per-domain HTTP header used by the ``web_fetch`` tool when contacting a host.

    Values are stored encrypted via :class:`EncryptedFieldDescriptor`.
    """

    domain = models.CharField(_("domain"), max_length=255)
    header_name = models.CharField(_("header name"), max_length=255)

    _header_value_encrypted = models.TextField(blank=True, null=True, editable=False)

    header_value = EncryptedFieldDescriptor("header_value")

    class Meta:
        verbose_name = _("web fetch auth header")
        verbose_name_plural = _("web fetch auth headers")
        ordering = ("domain", "header_name")
        constraints = [models.UniqueConstraint(fields=("domain", "header_name"), name="unique_web_fetch_auth_header")]

    _executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)

    def __str__(self) -> str:
        return f"{self.domain} → {self.header_name}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        super().save(*args, **kwargs)
        transaction.on_commit(type(self).invalidate_cache)

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        result = super().delete(*args, **kwargs)
        transaction.on_commit(type(self).invalidate_cache)
        return result

    def get_secret_hint(self) -> str | None:
        """Return a masked hint for the row's header value, or ``None`` if unset
        or if the stored ciphertext cannot be decrypted."""
        from core.encryption import DecryptionError, mask_secret

        try:
            value = self.header_value  # ty: ignore[invalid-attribute-access]
        except DecryptionError:
            return None
        if value is None:
            return None
        return mask_secret(value)

    @classmethod
    def _build_from_db(cls) -> dict[str, dict[str, Any]]:
        """Read all rows and build the grouped dict. Caller manages DB connections."""
        from pydantic import SecretStr

        from core.encryption import DecryptionError

        out: dict[str, dict[str, SecretStr]] = {}
        for row in cls.objects.all():
            try:
                value = row.header_value  # ty: ignore[invalid-attribute-access]
            except DecryptionError:
                # The descriptor already logs at exception level; log here so
                # operators can correlate "no auth headers sent" with the row PK.
                logger.warning("WebFetchAuthHeader row pk=%s could not be decrypted; skipping", row.pk)
                continue
            if value is None:
                continue
            out.setdefault(row.domain, {})[row.header_name] = SecretStr(value)
        return out

    @classmethod
    def _load_and_cache(cls) -> dict[str, dict[str, Any]]:
        """
        Read all rows from the database, cache the grouped dict, and return it.

        Safe to call from any thread: manages DB connections via
        ``close_old_connections`` for ``ThreadPoolExecutor`` use. A broad
        ``except`` is intentional: ``web_fetch`` is on the agent's hot path
        and a DB outage / migration gap should degrade to "no auth headers"
        rather than crash the tool. The exception is logged so operators can
        diagnose the underlying failure.
        """
        try:
            close_old_connections_outside_transactions()
            out = cls._build_from_db()
        except Exception:  # noqa: BLE001 — degrade gracefully on DB/migration/encryption errors
            logger.exception("WebFetchAuthHeader rows not available; falling back to empty dict")
            return {}
        finally:
            with contextlib.suppress(Exception):
                close_old_connections_outside_transactions()

        cache.set(WEB_FETCH_AUTH_HEADERS_CACHE_KEY, out, WEB_FETCH_AUTH_HEADERS_CACHE_TIMEOUT)
        return out

    @classmethod
    def get_cached(cls) -> dict[str, dict[str, Any]]:
        """
        Return all rows grouped by domain, with values wrapped in
        :class:`pydantic.SecretStr`.

        Async-safe: in async contexts the DB fallback runs in a
        :class:`ThreadPoolExecutor` to avoid Django's
        ``SynchronousOnlyOperation``. Cache hits are returned directly with
        no thread hop, since ``django.core.cache`` is async-safe.
        """
        cached = cache.get(WEB_FETCH_AUTH_HEADERS_CACHE_KEY)
        if cached is not None:
            return cached

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return cls._load_and_cache()

        try:
            return cls._executor.submit(cls._load_and_cache).result(timeout=5)
        except concurrent.futures.TimeoutError:
            logger.error("WebFetchAuthHeader lookup timed out (5s) in async context; falling back to empty dict")
            return {}
        except Exception:  # noqa: BLE001 — see _load_and_cache rationale
            logger.exception("WebFetchAuthHeader async lookup failed; falling back to empty dict")
            return {}

    @classmethod
    def invalidate_cache(cls) -> None:
        cache.delete(WEB_FETCH_AUTH_HEADERS_CACHE_KEY)


class Provider(models.Model):
    """
    Configurable model provider. Each row carries everything needed to call a
    provider — slug (used as ``slug:model_name`` prefix), wire protocol, base
    URL, encrypted API key, and optional extra headers.

    Four rows are seeded at migration time with ``is_locked=True`` so their
    slug and provider_type stay stable (``ModelName`` defaults reference them).
    """

    slug = models.SlugField(_("slug"), max_length=32, unique=True)
    display_name = models.CharField(_("display name"), max_length=64)
    provider_type = models.CharField(_("provider type"), max_length=32, choices=ProviderType.choices)
    base_url = models.URLField(_("base URL"), blank=True)
    _api_key_encrypted = models.TextField(blank=True, null=True, editable=False)
    api_key = EncryptedFieldDescriptor("api_key")
    extra_headers = models.JSONField(_("extra headers"), default=dict, blank=True)
    is_enabled = models.BooleanField(_("enabled"), default=True)
    use_responses_api = models.BooleanField(
        _("use Responses API"),
        default=False,
        help_text=_(
            "Only honored for OpenAI-typed providers. Enable for servers that expose"
            " /v1/responses (real OpenAI, some hosted gateways). Disable for"
            " /v1/chat/completions-only servers (vLLM, llama.cpp, most LiteLLM setups)."
        ),
    )
    send_reasoning_effort = models.BooleanField(
        _("send reasoning effort"),
        default=False,
        help_text=_(
            "Only honored for OpenAI-typed providers. Sends the thinking level as reasoning_effort for models"
            " DAIV does not know as OpenAI thinking models. Some servers reject the parameter."
        ),
    )
    max_output_tokens = models.PositiveIntegerField(
        _("maximum output tokens"),
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        help_text=_(
            "Only honored for OpenAI-typed providers. Caps each reply, reasoning included. Leave empty to use"
            " the server's own limit. It must fit the provider's smallest model: some servers reject a cap above a"
            " model's output limit or context window."
        ),
    )
    response_timeout_seconds = models.PositiveIntegerField(
        _("response timeout (seconds)"),
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        help_text=_(
            "Only honored for OpenAI-typed providers. How long to wait for the server to start or continue a"
            " reply. Leave empty to use the model request timeout. A higher value also delays the fallback"
            " model when the server is down."
        ),
    )
    max_concurrent_calls = models.PositiveIntegerField(
        _("maximum concurrent calls"),
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        help_text=_(
            "Only honored for OpenAI-typed providers. How many model calls DAIV makes to this provider at once, over"
            " all its processes. More calls wait their turn, and the wait does not count toward the response"
            " timeout. Leave empty for no limit."
        ),
    )
    verify_ssl = models.BooleanField(
        _("verify TLS certificates"),
        default=True,
        help_text=_(
            "Disable only for self-hosted endpoints behind an internal/self-signed CA."
            " Skipping verification exposes the connection to MITM attacks; prefer mounting"
            " the internal CA into the daiv containers when possible."
        ),
    )
    is_locked = models.BooleanField(default=False, editable=False)
    sort_order = models.PositiveSmallIntegerField(default=0)
    failure_kind = models.CharField(
        max_length=32, choices=ProviderFailureKind.choices, blank=True, default="", editable=False
    )
    failure_model = models.CharField(max_length=255, blank=True, default="", editable=False)
    failing_since = models.DateTimeField(null=True, editable=False)
    last_failed_at = models.DateTimeField(null=True, editable=False)

    class Meta:
        verbose_name = _("provider")
        verbose_name_plural = _("providers")
        ordering = ("sort_order", "slug")

    _executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # ``api_key`` is a descriptor (not a model field), so Django's default
        # ``__init__`` rejects it as an unknown keyword. Strip it out and set it
        # after the base initializer so the descriptor encrypts the plaintext.
        api_key = kwargs.pop("api_key", None)
        super().__init__(*args, **kwargs)
        if api_key is not None:
            self.api_key = api_key  # ty: ignore[invalid-assignment]

    def __str__(self) -> str:
        return f"{self.display_name} ({self.slug})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk and self.is_locked:
            original = type(self).objects.only("slug", "provider_type").get(pk=self.pk)
            if original.slug != self.slug or original.provider_type != self.provider_type:
                raise ValueError(f"Provider {original.slug!r} is locked; slug and provider_type cannot change.")
        self.failure_kind = ""
        self.failure_model = ""
        self.failing_since = None
        self.last_failed_at = None
        super().save(*args, **kwargs)
        # Defer invalidation to commit so concurrent readers can't repopulate the
        # cache with pre-commit data and mask the new row for the 5-min TTL.
        transaction.on_commit(type(self).invalidate_cache)

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        if self.is_locked:
            raise ValueError(f"Provider {self.slug!r} is locked and cannot be deleted.")
        result = super().delete(*args, **kwargs)
        transaction.on_commit(type(self).invalidate_cache)
        return result

    def get_secret_hint(self) -> str | None:
        """Return a masked hint for the row's API key, or ``None`` if unset
        or if the stored ciphertext cannot be decrypted."""
        from core.encryption import DecryptionError, mask_secret

        try:
            value = self.api_key  # ty: ignore[invalid-attribute-access]
        except DecryptionError:
            return None
        if value is None:
            return None
        return mask_secret(value)

    @property
    def is_openai(self) -> bool:
        return self.provider_type == ProviderType.OPENAI

    @dataclass(frozen=True)
    class Cached:
        """Frozen, cache-safe snapshot of a Provider row."""

        slug: str
        display_name: str
        provider_type: ProviderType
        base_url: str
        api_key: SecretStr | None
        extra_headers: dict[str, str]
        is_enabled: bool
        use_responses_api: bool
        verify_ssl: bool
        is_locked: bool
        sort_order: int
        failure_kind: str = ""
        failure_model: str = ""
        failing_since: datetime | None = None
        last_failed_at: datetime | None = None
        send_reasoning_effort: bool = False
        max_output_tokens: int | None = None
        response_timeout_seconds: int | None = None
        max_concurrent_calls: int | None = None

        def active_failure_kind(self, now: datetime) -> str:
            if not self.failure_kind or self.last_failed_at is None:
                return ""
            if now - self.last_failed_at > PROVIDER_FAILURE_TTL:
                return ""
            return self.failure_kind

    @classmethod
    def _build_from_db(cls) -> list[Provider.Cached]:
        from pydantic import SecretStr

        from core.encryption import DecryptionError

        out: list[Provider.Cached] = []
        for row in cls.objects.order_by("sort_order", "slug"):
            try:
                raw_key = row.api_key  # ty: ignore[invalid-attribute-access]
            except DecryptionError:
                logger.warning("Provider %r api_key could not be decrypted; treating it as unset", row.slug)
                raw_key = None
            api_key = SecretStr(raw_key) if raw_key else None
            out.append(
                cls.Cached(
                    slug=row.slug,
                    display_name=row.display_name,
                    provider_type=ProviderType(row.provider_type),
                    base_url=row.base_url,
                    api_key=api_key,
                    extra_headers=dict(row.extra_headers or {}),
                    is_enabled=row.is_enabled,
                    use_responses_api=row.use_responses_api,
                    verify_ssl=row.verify_ssl,
                    is_locked=row.is_locked,
                    sort_order=row.sort_order,
                    failure_kind=row.failure_kind,
                    failure_model=row.failure_model,
                    failing_since=row.failing_since,
                    last_failed_at=row.last_failed_at,
                    send_reasoning_effort=row.send_reasoning_effort,
                    max_output_tokens=row.max_output_tokens,
                    response_timeout_seconds=row.response_timeout_seconds,
                    max_concurrent_calls=row.max_concurrent_calls,
                )
            )
        return out

    @classmethod
    def _load_and_cache(cls) -> list[Cached]:
        try:
            close_old_connections_outside_transactions()
            out = cls._build_from_db()
        except Exception:  # noqa: BLE001
            logger.exception("Provider rows not available; falling back to empty list")
            return []
        finally:
            with contextlib.suppress(Exception):
                close_old_connections_outside_transactions()

        cache.set(PROVIDERS_CACHE_KEY, out, PROVIDERS_CACHE_TIMEOUT)
        return out

    @classmethod
    def get_cached_rows(cls) -> list[Cached]:
        cached = cache.get(PROVIDERS_CACHE_KEY)
        if cached is not None:
            return cached
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return cls._load_and_cache()
        try:
            return cls._executor.submit(cls._load_and_cache).result(timeout=5)
        except concurrent.futures.TimeoutError:
            logger.error("Provider lookup timed out (5s) in async context; returning empty list")
            return []
        except Exception:  # noqa: BLE001
            logger.exception("Provider async lookup failed; returning empty list")
            return []

    @classmethod
    def get_cached_by_slug(cls) -> dict[str, Provider.Cached]:
        return {row.slug: row for row in cls.get_cached_rows()}

    @classmethod
    def display_name_for(cls, slug: str) -> str:
        row = cls.get_cached_by_slug().get(slug)
        return row.display_name if row else slug

    @classmethod
    def invalidate_cache(cls) -> None:
        cache.delete(PROVIDERS_CACHE_KEY)
