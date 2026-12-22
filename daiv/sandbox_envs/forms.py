from __future__ import annotations

import json
import logging
import re
import uuid

from django import forms
from django.core.exceptions import NON_FIELD_ERRORS
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from core.constants import BEFORE_PUBLISH_MAX_COMMANDS
from core.site_settings import site_settings
from sandbox_envs.models import _ENV_VAR_NAME_RE, _REPO_ID_RE, ENV_VARS_MAX_ENTRIES, SandboxEnvironment, Visibility

logger = logging.getLogger("daiv.sandbox_envs")

MIB = 2**20
GIB = 2**30
_MEMORY_UNITS = {"MiB": MIB, "GiB": GIB}
_SWITCH_CHOICES = [("on", pgettext_lazy("switch", "On")), ("off", pgettext_lazy("switch", "Off"))]
# Valid HTTP field-name token (RFC 7230 §3.2.6). Rejects whitespace, ':' and control
# chars so a crafted header name can't smuggle a CR/LF header-injection into the sidecar.
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
# Placeholder shown for an unchanged secret; a submitted value equal to this (or "") means
# "keep the stored value" on edit. The JS editor and MCP read path emit the same string.
_MASK_SENTINEL = "******"
_MODEL_ERROR_FIELDS = {
    "env_vars": "env_vars_json",
    "repo_ids": "repo_ids_json",
    "egress_policy": "egress_json",
    "egress_secrets": "egress_json",
}


def _empty_egress_state() -> dict:
    """The egress editor's no-policy initial state (deny-all, no hosts). A fresh dict per call."""
    return {"default": "deny", "hosts": []}


class SandboxEnvironmentForm(forms.ModelForm):
    """Form for creating/editing a SandboxEnvironment.

    * Non-admins cannot select scope=GLOBAL.
    * When editing the GLOBAL default, env-locked fields are read-only and pre-filled
      from ``site_settings``; submitted values for those fields are ignored.
    """

    env_vars_json = forms.CharField(required=False, widget=forms.HiddenInput())
    repo_ids_json = forms.CharField(required=False, widget=forms.HiddenInput())
    egress_json = forms.CharField(required=False, widget=forms.HiddenInput())
    memory_value = forms.IntegerField(required=False, min_value=1)
    memory_unit = forms.ChoiceField(required=False, choices=[("MiB", "MiB"), ("GiB", "GiB")], initial="MiB")
    network_choice = forms.ChoiceField(required=False, choices=_SWITCH_CHOICES, initial="off")
    browser_choice = forms.ChoiceField(
        required=False,
        choices=_SWITCH_CHOICES,
        initial="off",
        help_text=_(
            "Lets the agent open pages in a headless browser beside the sandbox, when the site's Browser setting is "
            "on. It reaches services the agent starts in the sandbox, and only the hosts Network allows."
        ),
    )
    memory_mode = forms.ChoiceField(
        required=False, choices=[("default", "default"), ("custom", "custom")], initial="default"
    )
    cpu_mode = forms.ChoiceField(
        required=False, choices=[("default", "default"), ("custom", "custom")], initial="default"
    )
    before_publish_mode = forms.ChoiceField(
        required=False, choices=[("default", "default"), ("custom", "custom")], initial="default"
    )

    before_publish = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 3, "class": "font-mono"}),
        help_text=SandboxEnvironment._meta.get_field("before_publish").help_text,
    )

    class Meta:
        model = SandboxEnvironment
        # Excludes ``is_default`` deliberately: the template renders no checkbox,
        # so including it here would demote the default on save (missing
        # BooleanField → ``False``). Promotion is handled by a dedicated view.
        fields = ("name", "description", "scope", "base_image", "cpus", "before_publish")
        widgets = {"description": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, user=None, is_admin=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.is_admin = is_admin
        if not is_admin:
            # Non-admins cannot select GLOBAL. We restrict the available choices
            # rather than disabling the field, so a submitted GLOBAL value is
            # rejected by clean_scope / choice validation instead of being
            # silently coerced to the initial value.
            self.fields["scope"].choices = [(Visibility.USER.value, Visibility.USER.label)]
            self.fields["scope"].initial = Visibility.USER
        self.site_browser_enabled = site_settings.sandbox_browser_enabled
        instance = self.instance
        if instance.pk is not None:
            self.initial.setdefault("network_choice", "on" if instance.is_networked else "off")
            self.initial.setdefault("browser_choice", "on" if instance.browser_enabled else "off")
            if instance.memory_bytes:
                if instance.memory_bytes % GIB == 0:
                    self.initial.setdefault("memory_value", instance.memory_bytes // GIB)
                    self.initial.setdefault("memory_unit", "GiB")
                else:
                    self.initial.setdefault("memory_value", instance.memory_bytes // MIB)
                    self.initial.setdefault("memory_unit", "MiB")
            self.initial.setdefault("memory_mode", "custom" if instance.memory_bytes else "default")
            self.initial.setdefault("cpu_mode", "custom" if instance.cpus else "default")
            self.initial.setdefault(
                "before_publish_mode", "custom" if instance.before_publish is not None else "default"
            )
        self._stored_before_publish = instance.before_publish
        self.initial["before_publish"] = "\n".join(instance.before_publish or [])
        self.fields["env_vars_json"].initial = self._initial_env_vars_json()
        self.fields["repo_ids_json"].initial = self._initial_repo_ids_json()
        self.fields["egress_json"].initial = self._initial_egress_json()

    def add_error(self, field, error):
        """Attach model-validation errors keyed on model attributes (``repo_ids``,
        ``env_vars``, ...) to the form field that edits them, or to the non-field
        errors when no form field does, instead of raising ``ValueError``."""
        if field is None:
            error = forms.ValidationError(error)
            if hasattr(error, "error_dict"):
                remapped: dict[str, list] = {}
                for key, messages in error.error_dict.items():
                    target = _MODEL_ERROR_FIELDS.get(key, key)
                    if target not in self.fields:
                        target = NON_FIELD_ERRORS
                    remapped.setdefault(target, []).extend(messages)
                error = forms.ValidationError(remapped)
        super().add_error(field, error)

    def _initial_env_vars_json(self) -> str:
        """JSON string for the env-vars editor's initial state. Secret values
        are masked (rendered as ``""`` with a ``has_existing_value`` UI hint)
        so decrypted secrets never leak into page HTML. Returns ``"[]"`` for
        unsaved instances or when existing ciphertext cannot be decrypted —
        :meth:`_preserve_unchanged_secrets` still blocks save with a clear
        error on the POST path."""
        from core.encryption import DecryptionError

        if self.instance.pk is None:
            return "[]"
        try:
            rows = self.instance.env_vars or []
        except DecryptionError:
            logger.error(
                "env_vars decryption failed for SandboxEnvironment id=%s; rendering empty editor", self.instance.id
            )
            return "[]"
        masked = [
            {
                "name": r.get("name", ""),
                "value": "" if r.get("is_secret") else r.get("value", ""),
                "is_secret": bool(r.get("is_secret")),
                "has_existing_value": bool(r.get("is_secret")),
            }
            for r in rows
        ]
        return json.dumps(masked)

    def _initial_repo_ids_json(self) -> str:
        if self.instance.pk is None:
            return "[]"
        return json.dumps(list(self.instance.repo_ids or []))

    def _initial_egress_json(self) -> str:
        """JSON string for the egress editor's initial state. Credential values
        are masked (rendered as ``""`` with ``has_existing_value``) so decrypted
        secrets never leak into page HTML. Returns the empty-policy default for
        unsaved instances, envs with no policy, or when ciphertext can't be
        decrypted (the POST path still blocks via
        :meth:`_preserve_unchanged_egress_secrets`)."""
        from core.encryption import DecryptionError

        empty = json.dumps(_empty_egress_state())
        if self.instance.pk is None or not self.instance.is_networked:
            return empty
        policy = self.instance.egress_policy
        try:
            secrets = self.instance.egress_secrets or {}
        except DecryptionError:
            logger.error(
                "egress_secrets decryption failed for SandboxEnvironment id=%s; rendering empty credentials",
                self.instance.id,
            )
            secrets = {}
        hosts = []
        for rule in policy.get("rules", []):
            inject = rule.get("inject")
            has_cred = bool(inject) and inject in secrets
            hosts.append({
                "host": rule.get("host", ""),
                "methods": rule.get("methods") or ["*"],
                "secret_name": inject or "",
                # An absent/unknown inject makes the nested .get fall through to "" on its own.
                "header": secrets.get(inject, {}).get("header", ""),
                "value": "",
                "has_existing_value": has_cred,
            })
        return json.dumps({"default": policy.get("default", "deny"), "hosts": hosts})

    def clean_before_publish(self) -> list[str]:
        lines = [line.strip() for line in self.cleaned_data["before_publish"].splitlines()]
        return [line for line in lines if line]

    def clean_scope(self):
        scope = self.cleaned_data["scope"]
        if scope == Visibility.GLOBAL and not self.is_admin:
            raise forms.ValidationError(_("Only administrators can create global environments."))
        return scope

    def clean_env_vars_json(self):
        raw = (self.cleaned_data.get("env_vars_json") or "").strip()
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as err:
            raise forms.ValidationError(_("env_vars must be valid JSON.")) from err
        if not isinstance(parsed, list):
            raise forms.ValidationError(_("env_vars must be a list."))
        if len(parsed) > ENV_VARS_MAX_ENTRIES:
            raise forms.ValidationError(_("Too many environment variables (max %d).") % ENV_VARS_MAX_ENTRIES)
        seen: set[str] = set()
        cleaned: list[dict] = []
        for idx, entry in enumerate(parsed):
            if not isinstance(entry, dict):
                raise forms.ValidationError(_("env_vars entry at index %d must be an object.") % idx)
            entry_dict: dict = entry  # narrow for ty
            name = (entry_dict.get("name") or "").strip()
            if not _ENV_VAR_NAME_RE.match(name):
                raise forms.ValidationError(
                    _("Invalid env var name '%(name)s' at index %(idx)d.") % {"name": name, "idx": idx}
                )
            if name in seen:
                raise forms.ValidationError(_("Duplicate env var name '%s'.") % name)
            seen.add(name)
            cleaned.append({
                "name": name,
                "value": entry_dict.get("value", ""),
                "is_secret": bool(entry_dict.get("is_secret", False)),
            })
        return cleaned

    def clean_repo_ids_json(self):
        raw = (self.cleaned_data.get("repo_ids_json") or "").strip()
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as err:
            raise forms.ValidationError(_("repo_ids must be valid JSON.")) from err
        if not isinstance(parsed, list):
            raise forms.ValidationError(_("repo_ids must be a list."))
        cleaned: list[str] = []
        for idx, entry in enumerate(parsed):
            if not isinstance(entry, str):
                raise forms.ValidationError(_("repo_ids[%d] must be a string.") % idx)
            value = entry.strip()
            if not value:
                raise forms.ValidationError(_("repo_ids[%d] cannot be blank.") % idx)
            if not _REPO_ID_RE.match(value):
                raise forms.ValidationError(
                    _(
                        "Invalid repo id '%(value)s' at index %(idx)d. Use a slash-separated path "
                        "like 'owner/repo' or 'group/subgroup/repo'."
                    )
                    % {"value": value, "idx": idx}
                )
            cleaned.append(value)
        return cleaned

    def clean_egress_json(self):
        raw = (self.cleaned_data.get("egress_json") or "").strip()
        if not raw:
            return _empty_egress_state()
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as err:
            raise forms.ValidationError(_("Egress policy must be valid JSON.")) from err
        if not isinstance(parsed, dict):
            raise forms.ValidationError(_("Egress policy must be an object."))
        default = parsed.get("default", "deny")
        if default not in ("deny", "allow"):
            raise forms.ValidationError(_("Egress default must be 'deny' or 'allow'."))
        hosts_raw = parsed.get("hosts")
        if not isinstance(hosts_raw, list):
            raise forms.ValidationError(_("Egress hosts must be a list."))
        hosts: list[dict] = []
        for idx, entry in enumerate(hosts_raw):
            if not isinstance(entry, dict):
                raise forms.ValidationError(_("Egress host at index %d must be an object.") % idx)
            host = (entry.get("host") or "").strip()
            if not host:
                raise forms.ValidationError(_("Egress host at index %d cannot be blank.") % idx)
            methods = entry.get("methods")
            if isinstance(methods, list):
                methods = [str(m).strip().upper() for m in methods if str(m).strip()]
            if not methods:
                methods = ["*"]
            header = (entry.get("header") or "").strip()
            if header:
                if not _HEADER_NAME_RE.match(header):
                    raise forms.ValidationError(_("Invalid credential header name at index %d.") % idx)
                value = entry.get("value", "")
                if isinstance(value, str) and ("\r" in value or "\n" in value):
                    raise forms.ValidationError(_("Credential value at index %d must not contain newlines.") % idx)
            hosts.append({
                "host": host,
                "methods": methods,
                "header": header,
                "value": entry.get("value", ""),
                "secret_name": (entry.get("secret_name") or "").strip(),
                "has_existing_value": bool(entry.get("has_existing_value")),
            })
        return {"default": default, "hosts": hosts}

    def clean(self):
        cleaned = super().clean()
        mv = cleaned.get("memory_value")
        mu = cleaned.get("memory_unit") or "MiB"
        cleaned["memory_bytes"] = mv * _MEMORY_UNITS[mu] if mv else None
        if cleaned.get("memory_mode") == "custom" and mv is None:
            self.add_error("memory_value", _("Enter a memory value or switch back to default."))
        if cleaned.get("cpu_mode") == "custom" and cleaned.get("cpus") is None:
            self.add_error("cpus", _("Enter a CPU value or switch back to default."))
        self._clean_before_publish_mode(cleaned)
        choice = cleaned.get("network_choice") or "off"
        if choice == "off":
            # Off forces no network regardless of any editor state.
            policy, secrets = None, {}
        else:
            egress_parsed = cleaned.get("egress_json") or _empty_egress_state()
            policy, secrets = self._build_egress(egress_parsed)
            if policy is None:
                # On must permit something: at least one allowed host, or default=allow.
                self.add_error(
                    "network_choice",
                    _(
                        "Network is On but the egress policy permits nothing. Add at least one allowed host, "
                        "set the default to allow, or switch Network to Off."
                    ),
                )
        cleaned["egress_policy"], cleaned["egress_secrets"] = policy, secrets
        return cleaned

    def _clean_before_publish_mode(self, cleaned: dict) -> None:
        """*default* stores ``None`` (inherit the global default's list); *custom* stores the listed commands, where
        ``[]`` runs none. The global default has nothing to inherit, so its empty list is stored as ``None``."""
        if cleaned.get("before_publish_mode") != "custom":
            cleaned["before_publish"] = None
            return
        commands = cleaned.get("before_publish") or []
        if len(commands) > BEFORE_PUBLISH_MAX_COMMANDS:
            self.add_error(
                "before_publish",
                forms.ValidationError(
                    _("At most %(max)d commands."), code="too_many", params={"max": BEFORE_PUBLISH_MAX_COMMANDS}
                ),
            )
        elif not commands and self.instance.is_global_default:
            cleaned["before_publish"] = None

    def save(self, commit: bool = True) -> SandboxEnvironment:
        env_vars = self.cleaned_data.get("env_vars_json") or []
        instance: SandboxEnvironment = super().save(commit=False)
        instance.memory_bytes = self.cleaned_data.get("memory_bytes")
        instance.before_publish = self.cleaned_data.get("before_publish")
        instance.repo_ids = self.cleaned_data.get("repo_ids_json") or []
        if instance.scope == Visibility.GLOBAL:
            instance.user = None
        elif self.user is not None:
            instance.user = self.user
        if instance.pk is not None:
            env_vars = self._preserve_unchanged_secrets(instance, env_vars)
        instance.env_vars = env_vars
        egress_secrets = self.cleaned_data.get("egress_secrets") or {}
        if instance.pk is not None:
            egress_secrets = self._preserve_unchanged_egress_secrets(instance, egress_secrets)
        instance.egress_policy = self.cleaned_data.get("egress_policy")
        instance.egress_secrets = egress_secrets
        instance.browser_enabled = self.cleaned_data.get("browser_choice") == "on"
        if commit:
            instance.full_clean()
            instance.save()
            self._log_before_publish_change(instance)
        return instance

    def _log_before_publish_change(self, instance: SandboxEnvironment) -> None:
        if self._stored_before_publish == instance.before_publish:
            return
        logger.info(
            "Sandbox environment %s before_publish changed by user %s (commands: %s -> %s)",
            instance.pk,
            getattr(self.user, "pk", None),
            self._command_count(self._stored_before_publish),
            self._command_count(instance.before_publish),
        )

    @staticmethod
    def _command_count(commands: list[str] | None) -> int | str:
        return "default" if commands is None else len(commands)

    @staticmethod
    def _build_egress(parsed: dict) -> tuple[dict | None, dict]:
        """Translate the normalised egress editor state into the stored
        ``(egress_policy, egress_secrets)`` shapes. A host with a credential
        synthesises a named secret (``inject``); hosts without one get
        ``inject=None``.

        Returns ``(None, {})`` only when there are no rules **and** the default
        is ``deny`` (a deny-all with no allowed hosts stores no policy rather than
        an explicit deny-all, so re-saving an env without touching egress does not
        change its runtime behaviour). An allow-default with no rules *does* store
        a policy (allow-all). To block all outbound traffic, set **Network** to
        Off instead."""
        rules: list[dict] = []
        secrets: dict[str, dict] = {}
        for host in parsed["hosts"]:
            inject = None
            if host["header"]:
                name = host["secret_name"] or f"s_{uuid.uuid4().hex}"
                secrets[name] = {"header": host["header"], "value": host["value"]}
                inject = name
            rules.append({"host": host["host"], "methods": host["methods"], "inject": inject})
        if not rules and parsed["default"] != "allow":
            return None, {}
        # TLS inspection is not user-configurable: the proxy always intercepts every reachable
        # host so per-host credentials and method rules are enforceable. Always store "all".
        policy = {"default": parsed["default"], "intercept": "all", "rules": rules}
        return policy, secrets

    @staticmethod
    def _preserve_unchanged_egress_secrets(instance: SandboxEnvironment, submitted: dict) -> dict:
        """Restore the stored value for any submitted egress secret whose value is
        the masked sentinel (``""`` or ``"******"``), matched by synthesised
        ``secret_name`` against the instance's persisted ``egress_secrets``.

        Raises a form-level :class:`ValidationError` if existing ciphertext cannot
        be decrypted — proceeding would persist the mask and destroy the secret."""
        from core.encryption import DecryptionError

        try:
            existing = instance.egress_secrets or {}
        except DecryptionError as err:
            raise forms.ValidationError(
                _(
                    "Existing egress secrets could not be decrypted. Re-enter all credential values "
                    "before saving, or restore DAIV_ENCRYPTION_KEY."
                )
            ) from err
        out: dict[str, dict] = {}
        for name, sec in submitted.items():
            if sec.get("value", "") in ("", _MASK_SENTINEL) and name in existing:
                out[name] = {**sec, "value": existing[name].get("value", "")}
            else:
                out[name] = sec
        return out

    @staticmethod
    def _preserve_unchanged_secrets(instance: SandboxEnvironment, submitted_rows: list[dict]) -> list[dict]:
        """Restore the stored value for any submitted secret row whose value is
        empty (the masked sentinel) or the literal ``"******"`` mask. Matched by
        env-var name against the instance's currently persisted env_vars.

        Raises a form-level :class:`~django.core.exceptions.ValidationError` if
        existing ciphertext cannot be decrypted — proceeding would otherwise
        persist the ``"******"`` mask as the new value, destroying the secret.
        """
        from core.encryption import DecryptionError

        try:
            existing_rows = instance.env_vars or []
        except DecryptionError as err:
            raise forms.ValidationError(
                _(
                    "Existing environment variables could not be decrypted. Re-enter all secret values "
                    "before saving, or restore DAIV_ENCRYPTION_KEY."
                )
            ) from err
        existing = {r["name"]: r["value"] for r in existing_rows if r.get("name")}
        out: list[dict] = []
        for row in submitted_rows:
            name = row.get("name")
            if row.get("is_secret") and row.get("value") in ("", _MASK_SENTINEL) and name in existing:
                row = {**row, "value": existing[name]}
            out.append(row)
        return out
