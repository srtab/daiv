from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from functools import cache, cached_property
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple
from urllib.parse import urlparse

from django import forms
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import transaction
from django.forms.models import BaseModelFormSet, modelformset_factory
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from accounts.models import User
from automation.agent.model_spec import HTTPX_CLIENT_PROVIDER_TYPES, canonical_model_spec, parse_model_spec
from automation.agent.validators import is_usable_default
from automation.picker.context import AgentPicker
from automation.picker.defaults import AgentDefault
from core.languages import LanguageSelect, is_shipped, language_choices
from core.model_choice import EMPTY_CHOICE, VALID_LEVELS, ModelChoice, parse_model_choices
from core.models import (
    THINKING_OFF,
    THINKING_OFF_LABEL,
    Provider,
    ProviderType,
    SiteConfiguration,
    ThinkingLevelChoices,
    WebFetchAuthHeader,
)
from core.site_settings import MODEL_MAP_FIELDS, site_settings
from core.ssrf import parse_network
from core.validators import time_zone_names

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from django_stubs_ext import StrOrPromise

    from core.models import FieldGroup

logger = logging.getLogger("daiv.configuration")


class _BooleanCheckboxField(forms.BooleanField):
    """BooleanField for nullable model fields. Checked=True, unchecked=False."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("required", False)
        super().__init__(*args, **kwargs)
        self.template_name = "configuration/fields/checkbox.html"


class _SecretFormField(forms.CharField):
    """CharField for encrypted secret fields."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.template_name = "configuration/fields/secret.html"


class _NetworkListField(forms.CharField):
    """Networks in CIDR notation, one per line, cleaned to their canonical spelling; the resolved setting's tuple of
    networks, shown while an environment variable locks the field, is written the same way."""

    def __init__(self, *args, **kwargs):
        kwargs["widget"] = forms.Textarea(
            attrs={"rows": 4, "placeholder": "10.20.0.0/16\n192.168.40.0/24", "spellcheck": "false"}
        )
        super().__init__(*args, **kwargs)

    def prepare_value(self, value: Any) -> Any:
        if isinstance(value, (list, tuple)):
            return "\n".join(str(network) for network in value)
        return value

    def clean(self, value: Any) -> str | None:
        networks = []
        for line in str(self.prepare_value(value) or "").splitlines():
            if not (entry := line.strip()):
                continue
            try:
                networks.append(str(parse_network(entry)))
            except ValueError:
                raise forms.ValidationError(
                    _("“%(value)s” is not a network in CIDR notation, such as 10.20.0.0/16."),
                    code="invalid",
                    params={"value": entry},
                ) from None
        return "\n".join(networks) or None


_MEMORY_UNITS = {"MiB": 1024**2, "GiB": 1024**3, "bytes": 1}


class _MemoryAmount(NamedTuple):
    """An amount of memory as typed: a number and one of ``_MEMORY_UNITS``."""

    number: str
    unit: str


class _MemoryInput(forms.Widget):
    """A number and its unit, for a setting stored in bytes. A stored value shows in the largest unit that holds it
    whole, down to bytes, so posting it back never changes it."""

    template_name = "configuration/fields/memory_widget.html"

    def __init__(self, attrs: dict | None = None):
        super().__init__(attrs)
        self.default_bytes: int | None = None

    @staticmethod
    def _split(value: int) -> _MemoryAmount:
        unit = next(unit for unit in ("GiB", "MiB", "bytes") if value % _MEMORY_UNITS[unit] == 0)
        return _MemoryAmount(str(value // _MEMORY_UNITS[unit]), unit)

    def get_context(self, name: str, value: Any, attrs: dict | None) -> dict[str, Any]:
        context = super().get_context(name, value, attrs)
        default = self._split(self.default_bytes) if self.default_bytes else _MemoryAmount("", "MiB")
        if isinstance(value, int):
            value = self._split(value)
        amount = value or _MemoryAmount("", default.unit)
        context["widget"] |= {
            "number": amount.number,
            "unit": amount.unit,
            "units": ["MiB", "GiB", *(["bytes"] if amount.unit == "bytes" else [])],
            "placeholder": default.number,
        }
        return context

    def value_from_datadict(self, data: Mapping[str, Any], files: Any, name: str) -> _MemoryAmount | None:
        """A post without a unit is in bytes, as the setting is stored."""
        if name not in data:
            return None
        return _MemoryAmount(data[name].strip(), data.get(f"{name}_unit", "bytes"))


class _MemoryField(forms.IntegerField):
    """Bytes, typed as a whole number of MiB or GiB."""

    widget = _MemoryInput

    def to_python(self, value: Any) -> int | None:
        if not isinstance(value, _MemoryAmount):
            return super().to_python(value)
        if (number := super().to_python(value.number)) is None:
            return None
        if value.unit not in _MEMORY_UNITS:
            raise forms.ValidationError(_("Choose MiB or GiB."), code="invalid_unit")
        return number * _MEMORY_UNITS[value.unit]


class _TimeZoneInput(forms.TextInput):
    """A text input that suggests every IANA time zone name as the admin types, from a ``<datalist>``."""

    template_name = "configuration/fields/time_zone_widget.html"

    def get_context(self, name: str, value: Any, attrs: dict | None) -> dict[str, Any]:
        context = super().get_context(name, value, attrs)
        widget = context["widget"]
        widget["attrs"]["list"] = f"{widget['attrs'].get('id') or name}_options"
        widget["zones"] = sorted(time_zone_names())
        return context


# Model-name fields whose picker also sets a separate thinking_level
# field. The picker partial submits both inputs from one popover; the form must
# then hide the paired thinking-level field from the standard render loop so it
# doesn't double up as a Select dropdown.
_PAIRED_THINKING_FIELDS: dict[str, str] = {
    "agent_model_name": "agent_thinking_level",
    "agent_fallback_model_name": "agent_fallback_thinking_level",
    "agent_max_model_name": "agent_max_thinking_level",
}

assert set(_PAIRED_THINKING_FIELDS).issubset(SiteConfiguration.MODEL_NAME_FIELDS), (
    "_PAIRED_THINKING_FIELDS keys must be MODEL_NAME_FIELDS members"
)


class _AgentPickerWidget(forms.Widget):
    """The model picker as a settings field, which can be left unset. It posts a ``provider:model`` spec under the
    field's name and, with ``paired_thinking_field``, the level under that one, so the form keeps the paired field out
    of its render loop."""

    template_name = "configuration/fields/agent_picker_widget.html"

    def __init__(self, *, paired_thinking_field: str | None = None, allow_off: bool = False, attrs: dict | None = None):
        super().__init__(attrs)
        self.paired_thinking_field = paired_thinking_field
        self.allow_off = allow_off
        # What serves while the field is unset: a model, or a name where no one model does.
        self.default_model: str = ""
        self.default_name: str = ""
        self.default_thinking: str = ""
        self.initial_thinking: str = ""
        self.recent_models: Sequence[str] = ()
        # ``None`` asks whether an enabled provider still serves the stored model.
        self.stale: bool | None = None

    def get_context(self, name: str, value: Any, attrs: dict | None) -> dict[str, Any]:
        context = super().get_context(name, value, attrs)
        widget_ctx = context["widget"]
        merged_attrs = widget_ctx.get("attrs") or {}
        widget_ctx["picker"] = AgentPicker(
            model=value or "",
            thinking_level=self.initial_thinking,
            default=AgentDefault("use", canonical_model_spec(self.default_model), self.default_thinking),
            default_name=self.default_name,
            recent_models=self.recent_models,
            is_admin=True,
            stale=self.stale,
            field_name_model=name,
            field_name_thinking=self.paired_thinking_field or "",
            with_effort=self.paired_thinking_field is not None,
            allow_off=self.allow_off,
        )
        widget_ctx["locked"] = bool(merged_attrs.get("disabled"))
        widget_ctx["locked_title"] = merged_attrs.get("title", "")
        return context

    def value_from_datadict(self, data: dict[str, Any], files: dict[str, Any], name: str) -> str:  # ty: ignore[incompatible-method-override]
        """The picker submits the full ``provider:model`` spec under ``name``."""
        return (data.get(name) or "").strip()

    def id_for_label(self, id_: str) -> str:
        # The widget renders no single labelable element: the model input is hidden (settings)
        # or sr-only (run-time), the paired thinking input is always hidden, and the popover
        # trigger is a ``<button>``. Suppress the label-id binding so the surrounding template
        # drops the ``for`` attribute — pointing it at a hidden input would mislead autofill
        # heuristics and accessibility tools.
        return ""


def model_spec_error(model_spec: str) -> str | None:
    """Why ``model_spec`` cannot be used: no enabled Provider row with an API key serves it; ``None`` when one does."""
    try:
        row = parse_model_spec(model_spec).row
    except ValueError:
        return _("Unsupported model: %(m)s.") % {"m": model_spec}
    if not row.is_enabled:
        return _("Provider '%(s)s' is disabled. Enable it in the Providers section.") % {"s": row.slug}
    if row.api_key is None:
        return _("Provider '%(s)s' has no API key. Set it in the Providers section.") % {"s": row.slug}
    return None


class SiteConfigurationForm(forms.ModelForm):
    """
    ModelForm for :class:`~core.models.SiteConfiguration` with custom handling
    for encrypted secrets, nullable booleans, and environment-locked fields.

    Base CSS styles for inputs, selects, and checkboxes are centralised
    in the Tailwind source (``input.css``), so no per-field CSS class
    assignment is needed here.
    """

    # ``telegram_webhook_secret`` is generated by DAIV, never typed. Rendering it as a
    # secret input would let an admin overwrite the value the webhook route checks against.
    SECRET_FIELDS: ClassVar[tuple[str, ...]] = tuple(
        name for name in SiteConfiguration.ENCRYPTED_FIELDS if name != "telegram_webhook_secret"
    )

    # Set by ``_validate_telegram_token`` when Telegram was unreachable; surfaced by the view
    # as a warning beside the success banner, following ``_collect_provider_warnings``.
    telegram_token_warning: str | None = None

    class Meta:
        model = SiteConfiguration
        fields = [
            "time_zone",
            "language",
            "agent_model_name",
            "agent_thinking_level",
            "agent_fallback_model_name",
            "agent_fallback_thinking_level",
            "agent_max_model_name",
            "agent_max_thinking_level",
            "agent_recursion_limit",
            "model_request_timeout_seconds",
            "model_max_retries",
            "diff_to_metadata_model_name",
            "diff_to_metadata_fallback_model_name",
            "titling_model_name",
            "titling_fallback_model_name",
            "memory_extraction_model_name",
            "memory_extraction_fallback_model_name",
            "memory_consolidation_model_name",
            "memory_consolidation_min_pending",
            "memory_consolidation_max_pending_age_days",
            "memory_consolidation_min_interval_hours",
            "memory_max_lines",
            "memory_max_bytes",
            "run_classifier_model_name",
            "run_classifier_fallback_model_name",
            "web_search_enabled",
            "web_search_max_results",
            "web_search_engine",
            "web_search_searxng_url",
            "web_search_searxng_timeout_seconds",
            "web_fetch_enabled",
            "web_fetch_model_name",
            "web_fetch_cache_ttl_seconds",
            "web_fetch_timeout_seconds",
            "web_fetch_max_content_chars",
            "allowed_internal_networks",
            "sandbox_timeout",
            "sandbox_browser_enabled",
            "sandbox_browser_memory_bytes",
            "sandbox_browser_cpus",
            "suggest_context_file_enabled",
            "session_link_enabled",
            "rocketchat_enabled",
            "rocketchat_url",
            "rocketchat_user_id",
            "telegram_enabled",
            "pipeline_watch_enabled",
            "pipeline_watch_max_attempts",
            "jobs_throttle_rate",
            "jobs_max_session_repositories",
            "jobs_max_handoff_repositories",
            "auth_login_enabled",
            "auth_signup_open",
            "auth_client_id",
            "auth_gitlab_url",
            "auth_gitlab_server_url",
        ]
        field_classes: ClassVar[dict[str, type[forms.Field]]] = {
            "allowed_internal_networks": _NetworkListField,
            "sandbox_browser_memory_bytes": _MemoryField,
        }
        help_texts: ClassVar[dict[str, StrOrPromise]] = {
            "sandbox_browser_memory_bytes": _(
                "Memory limit of each run's browser, separate from the environment's. At least 256 MiB."
            )
        }
        error_messages: ClassVar[dict[str, dict[str, StrOrPromise]]] = {
            "sandbox_browser_memory_bytes": {"min_value": _("Enter at least 256 MiB.")}
        }
        widgets: ClassVar[dict[str, type[forms.Widget]]] = {"time_zone": _TimeZoneInput, "language": LanguageSelect}

    def __init__(
        self,
        *args: Any,
        env_locked_fields: set[str] | None = None,
        cleared_secrets: set[str] | None = None,
        field_defaults: dict[str, str] | None = None,
        group: FieldGroup | None = None,
        recent_models: Sequence[str] = (),
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        self._recent_models = recent_models
        self.env_locked_fields = env_locked_fields or set()
        self.cleared_secrets = cleared_secrets or set()
        self.group = group

        self._add_secret_fields()
        self._configure_widgets()
        # Order matters: _apply_env_locks sets checkbox initial values for
        # env-locked fields; _apply_defaults must run after and skip them.
        self._apply_env_locks()
        self._offer_shipped_languages()
        self._show_stored_thinking_off()
        self._apply_defaults(field_defaults or {})
        self._seed_paired_thinking_initials()
        self._mark_paired_thinking_fields()
        self._hide_inapplicable_auth_fields()
        self._restrict_to_group()

    # ------------------------------------------------------------------
    # Setup helpers
    # ------------------------------------------------------------------

    def _add_secret_fields(self) -> None:
        """Add virtual password fields for each encrypted field."""
        for name in self.SECRET_FIELDS:
            field_obj = _SecretFormField(
                label=self._secret_label(name),
                required=False,
                widget=forms.PasswordInput(attrs={"autocomplete": "off"}),
                help_text=self._secret_help_text(name),
            )
            field_obj.secret_hint = self.instance.get_secret_hint(name) if self.instance else None  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            field_obj.is_env_locked = name in self.env_locked_fields  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            self.fields[name] = field_obj

    def _configure_widgets(self) -> None:
        """Configure widgets, replace nullable booleans with checkbox fields, and set default field attributes."""
        from django.core.exceptions import FieldDoesNotExist
        from django.db import models

        for name, field_obj in list(self.fields.items()):
            if name in self.SECRET_FIELDS:
                continue  # already configured in _add_secret_fields

            # Replace Django's default NullBooleanSelect (Unknown/Yes/No dropdown)
            # with a standard BooleanField+CheckboxInput so checked=True, unchecked=False.
            try:
                model_field = SiteConfiguration._meta.get_field(name)
            except FieldDoesNotExist:
                model_field = None
            if isinstance(model_field, models.BooleanField) and model_field.null:
                new_field = _BooleanCheckboxField(label=field_obj.label, help_text=field_obj.help_text)
                new_field.is_env_locked = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
                new_field.secret_hint = None  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
                self.fields[name] = new_field
                continue

            if name in SiteConfiguration.THINKING_OFF_FIELDS:
                field_obj.choices = [("", ""), (THINKING_OFF, THINKING_OFF_LABEL), *ThinkingLevelChoices.choices]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
                field_obj.coerce = lambda value: "" if value == THINKING_OFF else value  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

            widget = field_obj.widget
            if isinstance(widget, (forms.TextInput, forms.NumberInput)) and name in SiteConfiguration.MODEL_NAME_FIELDS:
                paired = _PAIRED_THINKING_FIELDS.get(name)
                field_obj.widget = _AgentPickerWidget(
                    paired_thinking_field=paired, allow_off=paired in SiteConfiguration.THINKING_OFF_FIELDS
                )
                field_obj.widget.recent_models = self._recent_models
            elif isinstance(widget, forms.NumberInput):
                for validator in model_field.validators if model_field else ():  # ty: ignore[missing-union-attribute]
                    if isinstance(validator, MinValueValidator):
                        limit = validator.limit_value() if callable(validator.limit_value) else validator.limit_value
                        if "min" not in widget.attrs or float(widget.attrs["min"]) < limit:
                            widget.attrs["min"] = limit
                    elif isinstance(validator, MaxValueValidator):
                        limit = validator.limit_value() if callable(validator.limit_value) else validator.limit_value
                        if "max" not in widget.attrs or float(widget.attrs["max"]) > limit:
                            widget.attrs["max"] = limit
                widget.attrs.setdefault("min", "0")

            # Set template and default attributes on remaining non-secret fields
            field_obj.template_name = "configuration/fields/default.html"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            field_obj.is_env_locked = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            field_obj.secret_hint = None  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    def _apply_env_locks(self) -> None:
        """Disable fields locked by environment variables and set effective initial values."""
        from core.encryption import mask_secret
        from core.site_settings import site_settings

        for name in self.env_locked_fields:
            if name not in self.fields:
                continue
            field_obj = self.fields[name]
            field_obj.disabled = True
            field_obj.is_env_locked = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            field_obj.widget.attrs["title"] = _("Locked by environment variable")
            # When a field is locked by an env var the DB typically holds NULL,
            # so the widget would appear empty without setting the effective value.
            effective = getattr(site_settings, name, None)
            if isinstance(field_obj.widget, forms.CheckboxInput):
                self.initial[name] = bool(effective)
            elif effective is not None:
                self.initial[name] = effective
            # Env-locked secrets have NULL in the DB, so get_secret_hint returns
            # nothing. Generate a hint from the env value so the UI shows the field is set.
            if name in self.SECRET_FIELDS and effective is not None and not getattr(field_obj, "secret_hint", None):
                raw = effective.get_secret_value() if hasattr(effective, "get_secret_value") else str(effective)
                field_obj.secret_hint = mask_secret(raw)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        # A locked model's picker posts no level, which an enabled field would read as cleared.
        for model_field, thinking_field in _PAIRED_THINKING_FIELDS.items():
            if self.fields[model_field].disabled:
                self.fields[thinking_field].disabled = True

    def _offer_shipped_languages(self) -> None:
        """Offer only the shipped languages, with no blank choice, and show English while none is saved."""
        self.fields["language"].choices = language_choices()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        if not is_shipped(self.initial.get("language")):
            self.initial["language"] = settings.LANGUAGE_CODE

    def _show_stored_thinking_off(self) -> None:
        """Show a stored or env-locked ``""`` thinking level as Off; ``None`` stays the unset default."""
        for name in SiteConfiguration.THINKING_OFF_FIELDS:
            if self.initial.get(name) == "":
                self.initial[name] = THINKING_OFF

    def _apply_defaults(self, field_defaults: dict[str, str]) -> None:
        """Set effective defaults as placeholders, empty-choice labels, or checkbox initial values."""
        for name, default_str in field_defaults.items():
            if name not in self.fields or name in self.env_locked_fields:
                continue
            field_obj = self.fields[name]
            widget = field_obj.widget
            if isinstance(widget, _AgentPickerWidget):
                widget.default_model = default_str
                if widget.paired_thinking_field:
                    widget.default_thinking = field_defaults.get(widget.paired_thinking_field, "")
            elif isinstance(widget, _MemoryInput):
                widget.default_bytes = int(default_str)
            elif isinstance(widget, (forms.TextInput, forms.NumberInput)):
                widget.attrs.setdefault("placeholder", default_str)
            elif isinstance(widget, forms.Select) and hasattr(field_obj, "choices"):
                choices = list(field_obj.choices)  # ty: ignore[invalid-argument-type]
                if choices and choices[0][0] == "":
                    choices[0] = ("", gettext("Default (%(value)s)") % {"value": default_str})
                    field_obj.choices = choices  # ty: ignore[invalid-assignment]
            elif (
                isinstance(widget, forms.CheckboxInput) and self.instance and getattr(self.instance, name, None) is None
            ):
                # When DB value is NULL, show the checkbox with the default state
                self.initial[name] = default_str.lower() in ("true", "1", "yes", "on")

    def _seed_paired_thinking_initials(self) -> None:
        """Populate each paired picker's ``initial_thinking`` from the right source.

        On a bound form (POST) we MUST read from ``self.data`` so a validation-
        failure re-render shows the level just submitted, not the stored one.
        The model-name field already flows through ``BoundField.value()``, which
        has the same bound-prefers-data semantics; the level would silently
        revert without this mirror.

        Decoupled from ``_apply_defaults`` because the seed must run for *every*
        paired widget, not only the ones that happen to have an entry in
        ``field_defaults``.
        """
        source = self.data if self.is_bound else self.initial
        for model_field, thinking_field in _PAIRED_THINKING_FIELDS.items():
            if model_field not in self.fields:
                continue
            widget = self.fields[model_field].widget
            if isinstance(widget, _AgentPickerWidget):
                widget.initial_thinking = str(source.get(thinking_field, "") or "")

    def _mark_paired_thinking_fields(self) -> None:
        """Flag paired thinking-level fields so the render loop skips them.

        The picker bound to the partner model field already renders the hidden
        ``<input>`` for the thinking value, so showing the standalone Select on
        top of that would duplicate the POST key and confuse the UI. The form
        field stays in ``cleaned_data`` (and ``save`` still writes it, unless its
        model is locked) — only the rendering is suppressed.
        """
        for model_field, thinking_field in _PAIRED_THINKING_FIELDS.items():
            if model_field not in self.fields or thinking_field not in self.fields:
                continue
            self.fields[thinking_field].is_rendered_inline = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    def _hide_inapplicable_auth_fields(self) -> None:
        """Remove auth fields that don't apply to the current CODEBASE_CLIENT."""
        from codebase.base import GitPlatform
        from codebase.conf import settings as codebase_settings

        if codebase_settings.CLIENT == GitPlatform.GITHUB:
            for name in ("auth_gitlab_url", "auth_gitlab_server_url"):
                self.fields.pop(name, None)

    def _restrict_to_group(self) -> None:
        """When ``group`` is set, drop any field not in ``group.fields``."""
        if self.group is None:
            return
        allowed = set(self.group.fields)
        for name in list(self.fields):
            if name not in allowed:
                del self.fields[name]

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean() or {}
        for name in self.cleared_secrets & cleaned_data.keys():
            cleaned_data[name] = ""
        self._validate_model_api_keys(cleaned_data)
        self._validate_web_search_api_key(cleaned_data)
        self._validate_searxng_url(cleaned_data)
        self._validate_auth_credentials(cleaned_data)
        self._validate_telegram_token(cleaned_data)
        return cleaned_data

    def _validate_model_api_keys(self, cleaned_data: dict[str, Any]) -> None:
        """Validate that each chosen model resolves to an enabled, keyed Provider row."""
        for field_name in SiteConfiguration.MODEL_NAME_FIELDS:
            model_spec = cleaned_data.get(field_name)
            if model_spec and (error := model_spec_error(model_spec)):
                self.add_error(field_name, error)

    def _validate_web_search_api_key(self, cleaned_data: dict[str, Any]) -> None:
        """Validate that Tavily has an API key when selected."""
        from core.models import WebSearchEngineChoices

        if cleaned_data.get("web_search_engine") == WebSearchEngineChoices.TAVILY and not self._has_api_key(
            "web_search_api_key", cleaned_data
        ):
            self.add_error(
                "web_search_engine",
                _("Tavily requires an API key. Set the web search API key below or via environment variable."),
            )

    def _validate_searxng_url(self, cleaned_data: dict[str, Any]) -> None:
        """Require an endpoint for SearXNG while allowing other engines to leave it unset."""
        from core.models import WebSearchEngineChoices

        if (
            cleaned_data.get("web_search_engine") == WebSearchEngineChoices.SEARXNG
            and not cleaned_data.get("web_search_searxng_url")
            and "web_search_searxng_url" not in self.errors
        ):
            self.add_error("web_search_searxng_url", _("SearXNG requires a search endpoint URL."))

    def _validate_auth_credentials(self, cleaned_data: dict[str, Any]) -> None:
        """Validate that OAuth client ID and secret are configured as a pair."""
        if "auth_client_id" not in self.fields:
            return
        has_client_id = bool(cleaned_data.get("auth_client_id")) or bool(self.instance and self.instance.auth_client_id)
        has_secret = self._has_api_key("auth_client_secret", cleaned_data)
        if has_client_id and not has_secret:
            self.add_error("auth_client_secret", _("OAuth requires both a client ID and a client secret."))
        elif has_secret and not has_client_id:
            self.add_error("auth_client_id", _("OAuth requires both a client ID and a client secret."))

    def _validate_telegram_token(self, cleaned_data: dict[str, Any]) -> None:
        """Check a *typed* bot token against getMe.

        A form may do network I/O here — ``RocketChatBindingForm.clean`` already calls
        ``verify_username``. The outcome splits: a definitive rejection is a validation error,
        while a transport failure lets the save through with a warning, so a Telegram outage
        cannot block an unrelated configuration edit.
        """
        # An env-locked field is disabled, so Django cleans its *initial* value — the masked
        # ``str(SecretStr)``, never the token. The view's post-save sync uses the effective one.
        if "telegram_bot_token" in self.env_locked_fields:
            return
        token = cleaned_data.get("telegram_bot_token")
        if not token:
            return
        from notifications.telegram.client import TelegramError, TelegramPermanentError, TGClient

        try:
            TGClient(token=token).get_me()
        except TelegramPermanentError as exc:
            self.add_error("telegram_bot_token", _("Telegram rejected this bot token: %(err)s") % {"err": exc})
        except TelegramError as exc:
            logger.warning("Telegram getMe failed while validating a typed bot token: %s", exc)
            self.telegram_token_warning = str(
                _("Could not reach Telegram to verify the bot token; it was saved unverified.")
            )
        except Exception:
            # Narrower than TelegramError above so a bug in our own code reaches Sentry instead
            # of being reported to the admin as a Telegram outage.
            logger.exception("Unexpected failure validating a typed Telegram bot token")
            self.telegram_token_warning = str(
                _("Could not verify the bot token; it was saved unverified. Check the server logs.")
            )

    def _has_api_key(self, field_name: str, cleaned_data: dict[str, Any]) -> bool:
        """Check if an API key is available via env var, form submission, or existing DB value."""
        if field_name in self.env_locked_fields:
            return True
        if cleaned_data.get(field_name):
            return True
        if field_name in self.cleared_secrets:
            return False
        return bool(self.instance and self.instance.get_secret_hint(field_name))

    # ------------------------------------------------------------------
    # Save
    # ------------------------------------------------------------------

    def save(self, commit: bool = True) -> SiteConfiguration:
        """Saves only the columns this form can edit, so it never undoes another writer's concurrent save of the others,
        nor replaces the stored value of a locked setting."""
        instance = super().save(commit=False)
        update_fields = [
            name for name, field in self.fields.items() if name not in self.SECRET_FIELDS and not field.disabled
        ]

        for field_name in self.SECRET_FIELDS:
            if field_name in self.env_locked_fields:
                continue
            if field_name in self.cleared_secrets:
                setattr(instance, field_name, None)
            elif value := self.cleaned_data.get(field_name, ""):
                setattr(instance, field_name, value)
            else:
                continue
            update_fields.append(f"_{field_name}_encrypted")

        if commit:
            instance.save(update_fields=update_fields)
        return instance

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _secret_label(name: str) -> StrOrPromise | None:
        labels: dict[str, StrOrPromise] = {
            "web_search_api_key": _("Web Search API key"),
            "sandbox_api_key": _("Sandbox API key"),
            "auth_client_secret": _("Auth Client Secret"),
            "rocketchat_auth_token": _("Rocketchat Auth Token"),
            "telegram_bot_token": _("Telegram Bot Token"),
        }
        return labels.get(name)

    @staticmethod
    def _secret_help_text(name: str) -> str:
        labels: dict[str, str] = {
            "web_search_api_key": _("API key for Tavily web search engine."),
            "sandbox_api_key": _("API key for the sandbox service."),
            "auth_client_secret": _("OAuth application client secret for the configured Git platform."),
            "rocketchat_auth_token": _("The Rocket.Chat account's personal access token (X-Auth-Token)."),
            "telegram_bot_token": _("Bot token issued by @BotFather, in the form 123456:ABC-DEF."),
        }  # ty: ignore[invalid-assignment]
        return labels.get(name, "")


RUN_MODEL_LABEL = _("Run's model")


@dataclass(frozen=True)
class ModelEntry:
    """One ``{name: model and/or thinking level}`` entry of ``agent_skill_models`` or ``agent_subagent_models``, as its
    row shows it: ``default_label`` and ``default_thinking`` name what serves while the entry is unset."""

    site_field: str
    name: str
    label: StrOrPromise
    help_text: StrOrPromise
    default_label: StrOrPromise = RUN_MODEL_LABEL
    default_thinking: str = ""

    @property
    def field_name(self) -> str:
        return f"{self.site_field}__{self.name}"

    @property
    def thinking_field_name(self) -> str:
        return f"{self.field_name}__thinking"


class ModelEntriesForm(forms.Form):
    """A model picker per ``ModelEntry``, saved into the site's model maps without touching their
    other entries.

    A map set by its environment variable shows its value locked. Only a changed entry must name a usable model, so an
    entry whose provider went away is kept, flagged ``stale``, until someone picks another.
    """

    def __init__(
        self,
        entries: Sequence[ModelEntry],
        *args: Any,
        stored: SiteConfiguration,
        recent_models: Sequence[str] = (),
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.entries = {entry.field_name: entry for entry in entries}
        self.stale_reasons: dict[str, str] = {}
        self._stored = stored
        locks = {site_field: site_settings.is_env_locked(site_field) for site_field in MODEL_MAP_FIELDS}
        maps = {
            site_field: getattr(site_settings, site_field)
            if locked
            else parse_model_choices(getattr(stored, site_field), source=f"site {site_field}")
            for site_field, locked in locks.items()
        }
        spec_error = cache(model_spec_error)
        for field_name, entry in self.entries.items():
            locked = locks[entry.site_field]
            # Canonical, as the picker posts it back: a bare stored name would read as changed, and be cleared.
            choice = maps[entry.site_field].get(entry.name, EMPTY_CHOICE)
            value = canonical_model_spec(choice.model)
            thinking_name = self.add_prefix(entry.thinking_field_name)
            widget = _AgentPickerWidget(paired_thinking_field=thinking_name, allow_off=True)
            widget.default_name = str(entry.default_label)
            widget.recent_models = recent_models
            widget.default_thinking = entry.default_thinking
            if value and (reason := spec_error(value)):
                widget.stale = True
                self.stale_reasons[field_name] = reason
            if locked:
                widget.attrs["title"] = _("Locked by environment variable")
            self.fields[field_name] = forms.CharField(
                label=entry.label,
                help_text=entry.help_text,
                required=False,
                initial=value,
                disabled=locked,
                widget=widget,
            )
            self.fields[entry.thinking_field_name] = forms.CharField(
                required=False, initial=choice.thinking_level, disabled=locked
            )
            self.fields[field_name].widget.initial_thinking = str(self[entry.thinking_field_name].value() or "")

    @property
    def rows(self) -> list[dict[str, Any]]:
        """One row per entry for the templates: its model field, its fields' errors and why its model is stale."""
        return [
            {
                "field": self[name],
                "errors": [*self[name].errors, *self[entry.thinking_field_name].errors],
                "stale": self.stale_reasons.get(name, ""),
            }
            for name, entry in self.entries.items()
        ]

    @property
    def is_editable(self) -> bool:
        return any(not field.disabled for field in self.fields.values())

    def is_submitted(self, data: Mapping[str, Any]) -> bool:
        """Whether ``data`` posts this form's pickers; a POST that leaves them out keeps the stored entries."""
        return any(self.add_prefix(name) in data for name, field in self.fields.items() if not field.disabled)

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        for name in self.changed_data:
            if name in self.entries:
                if (spec := cleaned.get(name)) and (error := model_spec_error(spec)):
                    self.add_error(name, error)
            elif (level := cleaned.get(name, "").lower()) and level not in VALID_LEVELS:
                self.add_error(name, _("Unknown thinking level: %(l)s.") % {"l": level})
        return cleaned

    def apply_to(self, config: SiteConfiguration) -> list[str]:
        """Write the changed entries into ``config``; returns the fields it changed, for ``save(update_fields=...)``."""
        changed: list[str] = []
        for name, entry in self.entries.items():
            if name not in self.changed_data and entry.thinking_field_name not in self.changed_data:
                continue
            entries = dict(getattr(config, entry.site_field))
            choice = ModelChoice(self.cleaned_data[name], self.cleaned_data[entry.thinking_field_name].lower())
            if choice:
                entries[entry.name] = choice.stored()
            else:
                entries.pop(entry.name, None)
            setattr(config, entry.site_field, entries)
            if entry.site_field not in changed:
                changed.append(entry.site_field)
        return changed

    def save(self) -> None:
        """Save the changed entries under a row lock, leaving the maps' other entries and every other column."""
        with transaction.atomic():
            config = SiteConfiguration.objects.select_for_update().get(pk=self._stored.pk)
            if changed := self.apply_to(config):
                config.save(update_fields=changed)


WEB_FETCH_AUTH_HEADERS_FORMSET_PREFIX = "headers"

_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+\Z")


class WebFetchAuthHeaderForm(forms.ModelForm):
    """
    Form for one row of the web_fetch auth-headers formset.

    The ``header_value`` field is rendered as a password input and reuses
    the existing secret-field template for masked-hint UX.
    """

    header_value = _SecretFormField(
        label=_("header value"), required=False, widget=forms.PasswordInput(attrs={"autocomplete": "off"})
    )

    class Meta:
        model = WebFetchAuthHeader
        fields = ("domain", "header_name", "header_value")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["domain"].widget.attrs.update({"placeholder": "example.com", "aria-label": _("Domain")})
        self.fields["header_name"].widget.attrs.update({"placeholder": "X-API-Key", "aria-label": _("Header name")})
        self.fields["header_value"].widget.attrs.update({"aria-label": _("Header value")})
        hint = self.instance.get_secret_hint() if self.instance and self.instance.pk else None
        self.fields["header_value"].secret_hint = hint  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    def has_changed(self) -> bool:
        if self.empty_permitted and not any(
            (self[name].value() or "").strip() for name in ("domain", "header_name", "header_value")
        ):
            return False
        return super().has_changed()

    def clean_domain(self) -> str:
        value = (self.cleaned_data.get("domain") or "").strip().lower()
        if not value:
            return value
        if "://" in value or "/" in value or "?" in value or "#" in value or " " in value:
            raise forms.ValidationError(_("Enter a host only (e.g. example.com)."))
        parsed = urlparse(f"https://{value}")
        if parsed.hostname != value or parsed.port is not None:
            raise forms.ValidationError(_("Enter a host only (e.g. example.com)."))
        return value

    def clean_header_name(self) -> str:
        value = (self.cleaned_data.get("header_name") or "").strip()
        if value and not _HEADER_NAME_RE.match(value):
            raise forms.ValidationError(_("Use letters, digits, and hyphens only (e.g. X-API-Key)."))
        return value

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        keeping_existing_value = bool(self.instance and self.instance.pk and not cleaned.get("header_value"))
        present = {
            "domain": bool(cleaned.get("domain")),
            "header_name": bool(cleaned.get("header_name")),
            "header_value": bool(cleaned.get("header_value")) or keeping_existing_value,
        }
        if any(present.values()) and not all(present.values()):
            for field, is_present in present.items():
                if not is_present:
                    self.add_error(field, _("Required."))
        return cleaned

    def save(self, commit: bool = True) -> WebFetchAuthHeader:
        instance = super().save(commit=False)
        new_value = self.cleaned_data.get("header_value")
        if new_value:
            instance.header_value = new_value
        if commit:
            instance.save()
        return instance


class _WebFetchAuthHeaderFormset(BaseModelFormSet):
    def clean(self) -> None:
        super().clean()
        seen: set[tuple[str, str]] = set()
        for form in self.forms:
            if not form.cleaned_data or form.cleaned_data.get("DELETE"):
                continue
            pair = (form.cleaned_data.get("domain", ""), form.cleaned_data.get("header_name", ""))
            if not pair[0] or not pair[1]:
                continue
            if pair in seen:
                raise forms.ValidationError(
                    _("Duplicate (domain, header name) pair: %(domain)s / %(header)s.")
                    % {"domain": pair[0], "header": pair[1]}
                )
            seen.add(pair)


def build_web_fetch_auth_header_formset():
    """
    Factory for the model formset. Wrapped in a function so each request
    instantiates a fresh class.
    """
    return modelformset_factory(
        WebFetchAuthHeader, form=WebFetchAuthHeaderForm, formset=_WebFetchAuthHeaderFormset, extra=0, can_delete=True
    )


PROVIDERS_FORMSET_PREFIX = "providers"
_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")
# Matches a leading version segment on the URL path (``/v1``, ``/v2beta``, etc.).
# When the base_url's path doesn't start with one, openai-python appends paths
# verbatim and the request hits the wrong route — see
# ``ProviderForm.base_url_version_warning``. Case-insensitive so admins typing
# ``/V1`` don't trip a false-positive.
_VERSION_SEGMENT_RE = re.compile(r"^/v\d+[A-Za-z0-9._-]*(/|$)", re.IGNORECASE)


class ProviderForm(forms.ModelForm):
    """One row in the providers formset.

    Mirrors :class:`WebFetchAuthHeaderForm` for the secret/secret-hint UX:
    blank ``api_key`` on an existing instance preserves the stored secret;
    submitting a new value rotates it.
    """

    api_key = _SecretFormField(
        label=_("API key"), required=False, widget=forms.PasswordInput(attrs={"autocomplete": "off"})
    )
    # Submitted only when the user clicks the per-row "Clear" button, which sets
    # the row's hidden ``providers-N-clear_api_key`` input to "on" before
    # submitting. The button is type="button" so a stray Enter keypress can't
    # activate it.
    clear_api_key = forms.BooleanField(required=False)
    extra_headers = forms.CharField(
        label=_("Extra headers (JSON)"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 2, "placeholder": '{"X-Foo": "bar"}'}),
    )
    use_responses_api = _BooleanCheckboxField(label=_("Use Responses API"), required=False)
    send_reasoning_effort = _BooleanCheckboxField(label=_("Send reasoning effort"), required=False)
    max_output_tokens = forms.IntegerField(label=_("Maximum output tokens"), required=False, min_value=1)
    response_timeout_seconds = forms.IntegerField(label=_("Response timeout (seconds)"), required=False, min_value=1)
    max_concurrent_calls = forms.IntegerField(label=_("Maximum concurrent calls"), required=False, min_value=1)
    # Model default is True (verification on); mirror that as the form initial so a
    # brand-new row in the UI starts secure unless the admin explicitly opts out.
    verify_ssl = _BooleanCheckboxField(label=_("Verify TLS certificates"), required=False, initial=True)

    class Meta:
        model = Provider
        fields = (
            "slug",
            "display_name",
            "provider_type",
            "base_url",
            "api_key",
            "extra_headers",
            "is_enabled",
            "use_responses_api",
            "send_reasoning_effort",
            "max_output_tokens",
            "response_timeout_seconds",
            "max_concurrent_calls",
            "verify_ssl",
            "sort_order",
        )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields["api_key"].secret_hint = self.instance.get_secret_hint()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            if self.instance.is_locked:
                self.fields["slug"].disabled = True
                self.fields["provider_type"].disabled = True
        if self.instance and isinstance(self.instance.extra_headers, dict) and self.instance.extra_headers:
            self.initial.setdefault("extra_headers", json.dumps(self.instance.extra_headers))

    def has_changed(self) -> bool:
        # ``is_enabled`` default and ``sort_order`` initial would otherwise flip has_changed on empty rows.
        if self.empty_permitted and not any(
            (self[name].value() or "").strip()
            for name in ("slug", "display_name", "provider_type", "base_url", "api_key", "extra_headers")
        ):
            return False
        return super().has_changed()

    def clean_slug(self) -> str:
        value = (self.cleaned_data.get("slug") or "").strip()
        if value == "google":
            raise forms.ValidationError(_("'google' is a reserved alias."))
        if not _SLUG_RE.match(value):
            raise forms.ValidationError(
                _("Slug must start with a lowercase letter; lowercase letters, digits, '-' and '_'; max 32 chars.")
            )
        if self.instance and self.instance.pk and value != self.instance.slug:
            raise forms.ValidationError(_("Slug is immutable after creation; delete and re-add to change."))
        return value

    def clean_provider_type(self) -> str | None:
        value = self.cleaned_data.get("provider_type")
        if self.instance and self.instance.pk and self.instance.is_locked and value != self.instance.provider_type:
            raise forms.ValidationError(_("Locked provider; provider type cannot be changed."))
        return value

    def clean_base_url(self) -> str:
        value = (self.cleaned_data.get("base_url") or "").strip()
        if not value:
            return value
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https"):
            raise forms.ValidationError(_("Base URL must use http or https."))
        return value

    @cached_property
    def base_url_version_warning(self) -> str | None:
        if self["provider_type"].value() != ProviderType.OPENAI.value:
            return None
        base_url = (self["base_url"].value() or "").strip()
        if not base_url or _VERSION_SEGMENT_RE.match(urlparse(base_url).path):
            return None
        return _(
            "Base URL looks like it is missing a version segment (e.g. '/v1'). The OpenAI"
            " SDK appends paths verbatim, so requests may hit the wrong route."
        )  # ty: ignore[invalid-explicit-return]

    @cached_property
    def verify_ssl_warning(self) -> str | None:
        # langchain-anthropic / -google-genai don't expose ``http_client`` as a field, so
        # an admin who toggles verify_ssl=False on those types still gets full TLS
        # verification — warn so the silent override is visible at save time.
        if self["verify_ssl"].value():
            return None
        provider_type = self["provider_type"].value()
        if not provider_type or ProviderType(provider_type) in HTTPX_CLIENT_PROVIDER_TYPES:
            return None
        return _(
            "verify_ssl=False has no effect for this provider type — the SDK doesn't"
            " accept a custom HTTP client. Mount the CA into the daiv containers instead."
        )  # ty: ignore[invalid-explicit-return]

    def clean_extra_headers(self) -> dict:
        raw = (self.cleaned_data.get("extra_headers") or "").strip()
        if not raw:
            return {}
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError as e:
            raise forms.ValidationError(_("Invalid JSON: %s") % e) from e
        if not isinstance(decoded, dict):
            raise forms.ValidationError(_("Extra headers must be a JSON object."))
        for name, value in decoded.items():
            if not isinstance(name, str) or not _HEADER_NAME_RE.match(name):
                raise forms.ValidationError(_("Invalid header name: %s") % name)
            if not isinstance(value, str):
                raise forms.ValidationError(_("Header value for %s must be a string.") % name)
        return decoded

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        # Clearing implies disabling; skip the "required when enabled" check so
        # the click doesn't dead-end on a validation error. Drop any submitted
        # ``api_key`` too — keeps ``save`` and downstream readers (e.g. the
        # in-flight providers map) symmetric on "the key is gone."
        if cleaned.get("clear_api_key"):
            cleaned["is_enabled"] = False
            cleaned["api_key"] = ""
            return cleaned
        keeping_existing = bool(
            self.instance and self.instance.pk and self.instance.api_key and not cleaned.get("api_key")
        )
        # A disabled row with no key is a legitimate state (the seed rows ship this
        # way before an admin configures them); only require api_key when the row
        # is enabled or newly created.
        is_enabled = cleaned.get("is_enabled", False)
        if is_enabled and not cleaned.get("api_key") and not keeping_existing:
            self.add_error("api_key", _("Required when enabled."))
        return cleaned

    def save(self, commit: bool = True) -> Provider:
        instance = super().save(commit=False)
        if self.cleaned_data.get("clear_api_key"):
            instance.api_key = None
            instance.is_enabled = False
        elif new_key := self.cleaned_data.get("api_key"):
            instance.api_key = new_key
        if commit:
            instance.save()
        return instance


class _ProviderFormset(BaseModelFormSet):
    def clean(self) -> None:
        super().clean()
        seen: set[str] = set()
        for form in self.forms:
            if not form.cleaned_data:
                continue
            if form.cleaned_data.get("DELETE"):
                # Reject delete on a locked seed row here. ``Provider.delete``
                # also raises ValueError, but that surfaces as a 500 on the
                # admin POST; surfacing it as a formset error keeps the
                # response a normal re-render with a visible message.
                if form.instance and form.instance.pk and form.instance.is_locked:
                    raise forms.ValidationError(_("Locked provider '%s' cannot be deleted.") % form.instance.slug)
                continue
            slug = form.cleaned_data.get("slug")
            if not slug:
                continue
            if slug in seen:
                raise forms.ValidationError(_("Duplicate slug: %s") % slug)
            seen.add(slug)


def build_provider_formset():
    """Factory for the Provider model formset."""
    return modelformset_factory(Provider, form=ProviderForm, formset=_ProviderFormset, extra=0, can_delete=True)


class ServiceAccountModelForm(forms.ModelForm):
    """A service account's default model and thinking level, from the Model section of its page. A model DAIV can't
    use now is refused, so the saved defaults stay; a save ends the account's failure streak."""

    class Meta:
        model = User
        fields = ("default_agent_model", "default_agent_thinking_level")

    def clean_default_agent_model(self) -> str:
        model = (self.cleaned_data.get("default_agent_model") or "").strip()
        if model and not is_usable_default(model):
            raise forms.ValidationError(
                _("DAIV can't use %(model)s now. Pick another model."), code="unusable", params={"model": model}
            )
        return canonical_model_spec(model)

    def save(self, commit: bool = True) -> User:
        account = super().save(commit=False)
        if commit:
            account.save(update_fields=list(self.Meta.fields))
            account.end_default_model_streak()
        return account
