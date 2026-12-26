"""Shared form fields for any surface that submits an agent run.

The prompt-box UI emits a single ``repos`` hidden input containing a JSON
list of ``{repo_id, ref}`` entries. :class:`RepoListField` parses and validates
it so ``cleaned_data["repos"]`` is a list of dicts; the caller converts to
``RepoTarget`` and hands off to :func:`sessions.services.submit_batch_runs`.
"""

from __future__ import annotations

from django import forms
from django.utils.translation import gettext_lazy as _

from mcp_connectors.selection import (
    apply_switches,
    diff_selection,
    effective_selection,
    parse_plugin_switches,
    parse_server_names,
    pool_from_rows,
)
from mcp_connectors.services import deduped_pool_rows
from plugins.models import Plugin
from sandbox_envs.models import SandboxEnvironment

from core.models import ThinkingLevelChoices
from sessions.admission import (
    AdmissionError,
    RepoAccessError,
    assert_repo_access,
    check_agent_override,
    check_model_available,
    fill_account_defaults,
)
from sessions.validators import validate_repo_list


class RepoListField(forms.JSONField):
    """Form field for a JSON-encoded ``[{"repo_id", "ref"}, ...]`` hidden input.

    With ``required=False`` an *exactly-empty* list bypasses ``validate_repo_list``
    (which enforces a 1-entry minimum) — used by schedule templates where empty
    means "let users choose". Other falsy or malformed shapes still fall through
    to validation so the user sees an explicit error rather than a silent reset.
    """

    widget = forms.HiddenInput
    default_error_messages = {"invalid": _("Malformed repository list.")}

    def to_python(self, value):
        parsed = super().to_python(value)
        if parsed is None:
            return None
        if parsed == [] and not self.required:
            return []
        try:
            return validate_repo_list(parsed)
        except ValueError as err:
            raise forms.ValidationError(str(err)) from err

    def prepare_value(self, value):
        # Widget value is embedded verbatim into Alpine's initialRepos; empty must serialize as "[]", not "null".
        if value in (None, []):
            return "[]"
        return super().prepare_value(value)


class MCPSelectionField(forms.JSONField):
    """Hidden JSON list of checked MCP server names. ``required=False``; ``to_python`` rejects
    non-list-of-str and returns ``None`` for an absent value, which ``clean()`` reads as "leave the
    stored selection alone" — collapsing it to ``[]`` would let an unpopulated input (Alpine
    blocked, a scripted POST, a surface that doesn't render the picker) disable every server.
    ``prepare_value`` returns the list itself, not a JSON string: ``ComposerTools.form_context`` reads
    ``BoundField.value()`` and expects a list."""

    widget = forms.HiddenInput
    default_error_messages = {"invalid": _("Malformed MCP selection.")}
    parse = staticmethod(parse_server_names)

    def to_python(self, value):
        parsed = super().to_python(value)
        if parsed in (None, ""):
            return None
        try:
            return self.parse(parsed)
        except ValueError as err:
            raise forms.ValidationError(self.error_messages["invalid"], code="invalid") from err

    def bound_data(self, data, initial):
        """A rejected form posted without a selection shows the stored one again, which a valid one keeps."""
        return initial if data in (None, "") else super().bound_data(data, initial)

    def prepare_value(self, value):
        if isinstance(value, str):
            # Bound-form re-render: BoundField.value() feeds the raw submitted string back through
            # prepare_value; parse it so callers always see a list, degrading a malformed value to [].
            try:
                value = self.to_python(value)
            except forms.ValidationError:
                value = None
        return list(value) if value else []


class PluginSelectionField(MCPSelectionField):
    """Hidden JSON object of every plugin the page listed and whether it is on; absent, the stored switches stay, as
    with :class:`MCPSelectionField`. Its value is that object, never a JSON string."""

    default_error_messages = {"invalid": _("Malformed plugin selection.")}
    parse = staticmethod(parse_plugin_switches)

    def bound_data(self, data, initial):
        """A rejected form shows what was submitted over the stored switches, so a plugin its page never listed shows
        as it is."""
        try:
            submitted = self.to_python(data)
        except forms.ValidationError:
            submitted = None
        return {**(initial or {}), **(submitted or {})}

    def prepare_value(self, value):
        return value or {}


class AgentRunFieldsMixin(forms.Form):
    prompt = forms.CharField(label=_("Prompt"), required=True)
    repos = RepoListField(required=True)
    mcp_servers = MCPSelectionField(required=False)
    plugins = PluginSelectionField(required=False)
    agent_model = forms.CharField(
        label=_("Agent model"),
        required=False,
        empty_value="",
        help_text=_("Override the configured model for this run."),
    )
    agent_thinking_level = forms.ChoiceField(
        label=_("Thinking effort"), choices=[("", "")] + list(ThinkingLevelChoices.choices), required=False
    )
    sandbox_environment = forms.ModelChoiceField(
        # Queryset is scoped to the caller in ``__init__``; an empty default avoids
        # leaking other users' USER-scoped envs if a subclass forgets to pass ``user``.
        queryset=SandboxEnvironment.objects.none(),
        required=False,
        empty_label=_("(global default)"),
        label=_("Sandbox environment"),
    )

    def __init__(self, *args, user=None, owner=None, mcp_overrides=None, plugin_overrides=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        if "sandbox_environment" in self.fields and user is not None:
            self.fields["sandbox_environment"].queryset = SandboxEnvironment.objects.visible_to(user)

        # Pool is scoped to the run/schedule OWNER, not the editing admin, so an admin
        # editing a member's schedule sees the member's USER-scoped servers and personal plugins.
        self.mcp_owner = owner or user
        owner_id = getattr(self.mcp_owner, "pk", None)
        self.plugin_pool = list(Plugin.objects.pool_for(owner_id))
        self.mcp_rows = deduped_pool_rows(owner_id, plugins=self.plugin_pool)
        self.mcp_pool = pool_from_rows(self.mcp_rows)
        # The overrides arguments are for the instance-less forms (a copied schedule prefills from its
        # source); ``ModelForm`` subclasses fall back to the row being edited.
        instance = getattr(self, "instance", None)
        self.stored_mcp_overrides = mcp_overrides or getattr(instance, "mcp_overrides", {}) or {}
        self.stored_plugin_overrides = plugin_overrides or getattr(instance, "plugin_overrides", {}) or {}
        if "mcp_servers" in self.fields:
            self.fields["mcp_servers"].initial = sorted(effective_selection(self.stored_mcp_overrides, self.mcp_pool))
        if "plugins" in self.fields:
            plugins_on = effective_selection(self.stored_plugin_overrides, self.plugin_pool)
            self.fields["plugins"].initial = {plugin.name: plugin.name in plugins_on for plugin in self.plugin_pool}

    def clean(self):
        cleaned = super().clean() or {}
        # Each check reports on its own field, so a request failing both shows both errors.
        try:
            cleaned["agent_model"], cleaned["agent_thinking_level"] = check_agent_override(
                cleaned.get("agent_model"), cleaned.get("agent_thinking_level")
            )
        except AdmissionError as err:
            self.add_error("agent_model", str(err))

        repo_ids = [entry["repo_id"] for entry in cleaned.get("repos") or []]
        if self.user is not None and repo_ids:
            try:
                assert_repo_access(self.user, repo_ids)
            except RepoAccessError as err:
                self.add_error("repos", err.named())
        # A refused repository leaves ``repos`` in error: say nothing of the model it sets.
        if not self.has_error("repos") and not self.has_error("agent_model"):
            defaults = fill_account_defaults(self.mcp_owner, cleaned["agent_model"], cleaned["agent_thinking_level"])
            try:
                check_model_available(defaults.agent_model, repo_ids)
            except AdmissionError as err:
                self.add_error("agent_model", str(err))

        # Absent leaves the stored selection alone, matching the chat endpoint
        # (``chat/api/views.py``); an empty list is a real answer and still diffs.
        submitted = cleaned.get("mcp_servers")
        cleaned["mcp_overrides"] = (
            diff_selection(set(submitted), self.mcp_pool, self.stored_mcp_overrides)
            if submitted is not None
            else self.stored_mcp_overrides
        )
        cleaned["plugin_overrides"] = apply_switches(
            cleaned.get("plugins") or {}, self.plugin_pool, self.stored_plugin_overrides
        )
        return cleaned
